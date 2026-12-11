"""Input projection, recurrent update and gated output projection for Qwen3.5-9B GDN."""

import os
from dataclasses import dataclass
from typing import Optional, Tuple

import torch

from sgl_kernel_zeus_triton import jit as _jit  # noqa: F401
import triton
import triton.language as tl
from triton.backends.triton_shared import language as ztl

# zecc loads this source file directly, so use absolute imports.
from sgl_kernel_zeus_triton.qw35_9b._decode_fusion import GdnDecodeFusion, launch_or_prepare
from triton.backends.triton_shared.language import pe_dot
from sgl_kernel_zeus_triton.common._tile_selection import token_tile
from sgl_kernel_zeus_triton.qw35_9b.norm.sgl_rmsnorm_triton import (
    _fused_add_rmsnorm_single_row,
    _norm_matrix_4096,
    pre_norm_write_tp4,
    validate_pre_norm,
)


CORE_NUM = 2
BLOCK_M = 4              # default decode token tile
WEIGHT_ROW_ALIGN = 64    # BF16 LocalMem weight row storage alignment


# Input projection and weight packing

INPUT_BLOCK_N = 128            # GEMM output tile = pack row-split/padding granularity
# Compute tuning:
BLOCK_K = 2048           # balanced fast-path K tile
_HEAD_ALIGNED_META = (8192, 4096, 32, 128, 4096)
_PROJECTION_ENV = "ZEUS_QWEN35_GDN_PROJECTION"


def _pad_input_block_n(x: int) -> int:
    return (x + INPUT_BLOCK_N - 1) // INPUT_BLOCK_N * INPUT_BLOCK_N


@triton.jit
def _gdn_project_tile(a_tpl, w_tpl, m_start, k_blocks, BLOCK_K: tl.constexpr):
    """FP32 K reduction shared by paired, tail and narrow projection tiles."""
    # Peel the first K tile so PE starts without a zero-init accumulator.
    a = tl.load(tl.advance(a_tpl, (m_start, 0)),
                boundary_check=(0, 1), padding_option="zero")
    wt = tl.load(w_tpl, memory_type="weight",
                 boundary_check=(0, 1), padding_option="zero")
    acc = tl.dot(a, tl.trans(wt), out_dtype=tl.float32)
    for k_block in tl.range(1, k_blocks):
        k_start = k_block * BLOCK_K
        a = tl.load(tl.advance(a_tpl, (m_start, k_start)),
                    boundary_check=(0, 1), padding_option="zero")
        wt = tl.load(tl.advance(w_tpl, (0, k_start)),
                     memory_type="weight", boundary_check=(0, 1),
                     padding_option="zero")
        acc += tl.dot(a, tl.trans(wt), out_dtype=tl.float32)
    return acc


@triton.jit
def _gdn_project_resident_pair(a_first, a_second, w_tpl, BLOCK_K: tl.constexpr):
    """Reuse the two activation tiles at the calibrated H=4096 width."""
    w_first = tl.load(w_tpl, memory_type="weight",
                      boundary_check=(0, 1), padding_option="zero")
    if a_first.shape[0] == 1 and BLOCK_K == 2048:
        acc = pe_dot(a_first, tl.trans(w_first), "KC", 1, 8, 16)
    else:
        acc = tl.dot(a_first, tl.trans(w_first), out_dtype=tl.float32)
    w_second = tl.load(tl.advance(w_tpl, (0, BLOCK_K)), memory_type="weight",
                       boundary_check=(0, 1), padding_option="zero")
    if a_first.shape[0] == 1 and BLOCK_K == 2048:
        return acc + pe_dot(a_second, tl.trans(w_second), "KC", 1, 8, 16)
    else:
        return acc + tl.dot(a_second, tl.trans(w_second), out_dtype=tl.float32)


@triton.jit
def _gdn_decay_gate(a, dt_tpl, ae_tpl):
    dt = tl.load(dt_tpl, boundary_check=(0,), padding_option="zero")
    ae = tl.load(ae_tpl, boundary_check=(0,), padding_option="zero")
    return (-ae[None, :]) * tl.zeus.softplus(a + dt[None, :])


@triton.jit
def sgl_linear_bf16_gdn_in_kernel(
    a_ptr,                   # hidden [M, H] bf16 row-major
    w_desc_ptr,              # *i64  2-core W descriptor (per-core slab bases)
    qkv_ptr,                 # [M, C] bf16
    z_ptr,                   # [M, VD] bf16
    g_ptr,                   # [M, Hv] fp32  (core1: fused GDN gate)
    beta_ptr,                # [M, Hv] fp32  (core1: fused sigmoid)
    dt_bias_ptr,             # *fp32 [Hv]  gate bias (one per head = one per col)
    a_exp_ptr,               # *fp32 [Hv]  exp(A_log), one per head
    M,                       # runtime token count; shared across batches
    H,                       # runtime extent for the K-tail fallback
    C: tl.constexpr,
    VD: tl.constexpr,
    Hv: tl.constexpr,
    qkv_pc: tl.constexpr,     # core0 qkv span; core1 starts here
    z_pc: tl.constexpr,       # whole z span, padded to 128
    CORE_NUM: tl.constexpr,
    BLOCK_M: tl.constexpr,
    BLOCK_N: tl.constexpr,
    BLOCK_K: tl.constexpr,
    WEIGHT_ROW_ALIGN: tl.constexpr,
    H_STATIC: tl.constexpr = 0,
    RESIDENT_H4096: tl.constexpr = False,
    PROJECTION_TILES: tl.constexpr = 2,
    PAIR_GATE_PROJECTION: tl.constexpr = False,
):
    # Fixed layer widths can fold K-loop bounds and descriptor arithmetic.
    # Keep runtime H for non-divisible widths: static K-tail descriptors have
    # historically failed on this backend (for example H=1088 and H=2560).
    if H_STATIC > 0:
        tl.static_assert(H_STATIC % BLOCK_K == 0)
        H = H_STATIC
    qkv_tail_rows: tl.constexpr = C - qkv_pc if C > qkv_pc else 0
    QKV_TAIL_PAD: tl.constexpr = triton.cdiv(qkv_tail_rows, BLOCK_N) * BLOCK_N
    core_id = tl.program_id(axis=0)
    w = tl.load(w_desc_ptr + core_id).to(tl.pointer_type(tl.bfloat16))

    total_m_blocks = tl.cdiv(M, BLOCK_M)
    k_blocks = tl.cdiv(H, BLOCK_K)
    pkstride = tl.cdiv(H, WEIGHT_ROW_ALIGN) * WEIGHT_ROW_ALIGN

    a_tpl = tl.make_block_ptr(
        base=a_ptr, shape=(M, H), strides=(H, 1), offsets=(0, 0),
        block_shape=(BLOCK_M, BLOCK_K), order=(1, 0),
    )
    qkv_tpl = tl.make_block_ptr(
        base=qkv_ptr, shape=(M, C), strides=(C, 1), offsets=(0, 0),
        block_shape=(BLOCK_M, BLOCK_N), order=(1, 0),
    )
    z_tpl = tl.make_block_ptr(
        base=z_ptr, shape=(M, VD), strides=(VD, 1), offsets=(0, 0),
        block_shape=(BLOCK_M, BLOCK_N), order=(1, 0),
    )
    # Paired tiles use a wider accumulator; BLOCK_N remains the pack ABI.
    qkv_pair_tpl = tl.make_block_ptr(
        base=qkv_ptr, shape=(M, C), strides=(C, 1), offsets=(0, 0),
        block_shape=(BLOCK_M, PROJECTION_TILES * BLOCK_N), order=(1, 0),
    )
    z_pair_tpl = tl.make_block_ptr(
        base=z_ptr, shape=(M, VD), strides=(VD, 1), offsets=(0, 0),
        block_shape=(BLOCK_M, PROJECTION_TILES * BLOCK_N), order=(1, 0),
    )
    g_tpl = tl.make_block_ptr(
        base=g_ptr, shape=(M, Hv), strides=(Hv, 1), offsets=(0, 0),
        block_shape=(BLOCK_M, BLOCK_N), order=(1, 0),
    )
    beta_tpl = tl.make_block_ptr(
        base=beta_ptr, shape=(M, Hv), strides=(Hv, 1), offsets=(0, 0),
        block_shape=(BLOCK_M, BLOCK_N), order=(1, 0),
    )
    # Gate vectors are per-head, and in GDN one head IS one gate column, so no
    # per-column pre-expansion is needed (unlike the KDA gate's [P] vectors).
    dt_tpl = tl.make_block_ptr(
        base=dt_bias_ptr, shape=(Hv,), strides=(1,), offsets=(0,),
        block_shape=(BLOCK_N,), order=(0,),
    )
    ae_tpl = tl.make_block_ptr(
        base=a_exp_ptr, shape=(Hv,), strides=(1,), offsets=(0,),
        block_shape=(BLOCK_N,), order=(0,),
    )

    # Bound each core's loops to its REAL rows: iterating a fully-masked store
    # block corrupts the output on some shapes (see linear_bf16_kda_in).
    qkv_col0 = tl.where(core_id == 0, 0, qkv_pc)
    my_qkv_rows = tl.where(core_id == 0, tl.minimum(qkv_pc, C), tl.maximum(0, C - qkv_pc))
    my_z_rows = tl.where(core_id == 0, 0, VD)
    my_qkv_blocks = tl.cdiv(my_qkv_rows, BLOCK_N)
    my_z_blocks = tl.cdiv(my_z_rows, BLOCK_N)

    for m_block in tl.range(total_m_blocks):
        m_start = m_block * BLOCK_M
        if RESIDENT_H4096:
            tl.static_assert(H_STATIC == 4096 and BLOCK_K == 2048)
            a_first = tl.load(tl.advance(a_tpl, (m_start, 0)),
                              boundary_check=(0, 1), padding_option="zero")
            a_second = tl.load(tl.advance(a_tpl, (m_start, BLOCK_K)),
                               boundary_check=(0, 1), padding_option="zero")

        # ── segment 1: mixed_qkv (q|k|v checkpoint layout, no head expansion) ──
        # A single wide dot shares hidden across two adjacent output tiles.
        # Pair only live tiles within this segment; handle any odd tile below.
        for n_pair in tl.range(my_qkv_blocks // PROJECTION_TILES):
            lo = n_pair * (PROJECTION_TILES * BLOCK_N)
            w_off = (lo).to(tl.int64) * pkstride
            w_pair_tpl = tl.make_block_ptr(
                base=w + w_off, shape=(PROJECTION_TILES * BLOCK_N, H), strides=(H, 1),
                offsets=(0, 0), block_shape=(PROJECTION_TILES * BLOCK_N, BLOCK_K), order=(1, 0),
            )
            if RESIDENT_H4096:
                acc_pair = _gdn_project_resident_pair(a_first, a_second, w_pair_tpl, BLOCK_K)
            else:
                acc_pair = _gdn_project_tile(a_tpl, w_pair_tpl, m_start, k_blocks, BLOCK_K)
            tl.store(tl.advance(qkv_pair_tpl, (m_start, qkv_col0 + lo)),
                     acc_pair.to(tl.bfloat16), boundary_check=(0, 1))

        # Zero or one unpaired tile uses the original single-tile reduction.
        for n_block in tl.range((my_qkv_blocks // PROJECTION_TILES) * PROJECTION_TILES, my_qkv_blocks):
            lo = n_block * BLOCK_N
            w_off = lo.to(tl.int64) * pkstride
            w_tpl = tl.make_block_ptr(
                base=w + w_off, shape=(BLOCK_N, H), strides=(H, 1),
                offsets=(0, 0), block_shape=(BLOCK_N, BLOCK_K), order=(1, 0),
            )
            if RESIDENT_H4096:
                acc = _gdn_project_resident_pair(a_first, a_second, w_tpl, BLOCK_K)
            else:
                acc = _gdn_project_tile(a_tpl, w_tpl, m_start, k_blocks, BLOCK_K)
            tl.store(tl.advance(qkv_tpl, (m_start, qkv_col0 + lo)),
                     acc.to(tl.bfloat16), boundary_check=(0, 1))

        # ── segment 2: z (output gate operand, consumed by rms_silu_gated_o_proj) ──
        # A single wide dot shares hidden across two adjacent output tiles.
        # Pair only live tiles within this segment; handle any odd tile below.
        for n_pair in tl.range(my_z_blocks // PROJECTION_TILES):
            lo = n_pair * (PROJECTION_TILES * BLOCK_N)
            w_off = (QKV_TAIL_PAD + lo).to(tl.int64) * pkstride
            w_pair_tpl = tl.make_block_ptr(
                base=w + w_off, shape=(PROJECTION_TILES * BLOCK_N, H), strides=(H, 1),
                offsets=(0, 0), block_shape=(PROJECTION_TILES * BLOCK_N, BLOCK_K), order=(1, 0),
            )
            if RESIDENT_H4096:
                acc_pair = _gdn_project_resident_pair(a_first, a_second, w_pair_tpl, BLOCK_K)
            else:
                acc_pair = _gdn_project_tile(a_tpl, w_pair_tpl, m_start, k_blocks, BLOCK_K)
            tl.store(tl.advance(z_pair_tpl, (m_start, lo)),
                     acc_pair.to(tl.bfloat16), boundary_check=(0, 1))

        # Zero or one unpaired tile uses the original single-tile reduction.
        for n_block in tl.range((my_z_blocks // PROJECTION_TILES) * PROJECTION_TILES, my_z_blocks):
            lo = n_block * BLOCK_N
            w_off = (QKV_TAIL_PAD + lo).to(tl.int64) * pkstride
            w_tpl = tl.make_block_ptr(
                base=w + w_off, shape=(BLOCK_N, H), strides=(H, 1),
                offsets=(0, 0), block_shape=(BLOCK_N, BLOCK_K), order=(1, 0),
            )
            if RESIDENT_H4096:
                acc = _gdn_project_resident_pair(a_first, a_second, w_tpl, BLOCK_K)
            else:
                acc = _gdn_project_tile(a_tpl, w_tpl, m_start, k_blocks, BLOCK_K)
            tl.store(tl.advance(z_tpl, (m_start, lo)),
                     acc.to(tl.bfloat16), boundary_check=(0, 1))

        # Both narrow projections belong to core1; K reduction is unchanged.
        if core_id == 1:
            if PAIR_GATE_PROJECTION:
                # The packed A and B slabs are adjacent after Z.
                offset = tl.full((), QKV_TAIL_PAD + z_pc, tl.int64) * pkstride
                pair = tl.make_block_ptr(
                    w + offset, (2 * BLOCK_N, H), (H, 1), (0, 0),
                    (2 * BLOCK_N, BLOCK_K), (1, 0),
                )
                ab = _gdn_project_resident_pair(a_first, a_second, pair, BLOCK_K)
                a = tl.zeus.sram_subview(ab, (0, 0), (BLOCK_M, BLOCK_N))
                b = tl.zeus.sram_subview(ab, (0, BLOCK_N), (BLOCK_M, BLOCK_N))
                g = _gdn_decay_gate(a, dt_tpl, ae_tpl)
                beta = tl.zeus.sigmoid(b, approx="fast", seg_num=64)
                tl.store(tl.advance(g_tpl, (m_start, 0)), g, boundary_check=(0, 1))
                tl.store(tl.advance(beta_tpl, (m_start, 0)), beta, boundary_check=(0, 1))
            else:
                for gate_id in tl.static_range(2):
                    w_off = tl.full((), QKV_TAIL_PAD + z_pc + gate_id * BLOCK_N, tl.int64) * pkstride
                    w_tpl = tl.make_block_ptr(
                        base=w + w_off, shape=(BLOCK_N, H), strides=(H, 1),
                        offsets=(0, 0), block_shape=(BLOCK_N, BLOCK_K), order=(1, 0),
                    )
                    if RESIDENT_H4096:
                        acc_n = _gdn_project_resident_pair(a_first, a_second, w_tpl, BLOCK_K)
                    else:
                        acc_n = _gdn_project_tile(a_tpl, w_tpl, m_start, k_blocks, BLOCK_K)
                    if gate_id == 0:
                        g = _gdn_decay_gate(acc_n, dt_tpl, ae_tpl)
                        tl.store(tl.advance(g_tpl, (m_start, 0)), g, boundary_check=(0, 1))
                    else:
                        beta = tl.zeus.sigmoid(acc_n, approx="fast", seg_num=64)
                        tl.store(tl.advance(beta_tpl, (m_start, 0)), beta, boundary_check=(0, 1))


def pack_gdn_input_projection(in_proj_qkv, in_proj_z, in_proj_a, in_proj_b, A_log, dt_bias,
         *, layout: Optional[str] = None):
    """Pack one TP rank's GDN input weights + fused-gate params.

    Args (bf16 weights, fp32 gate params, TP-local):
        ``in_proj_qkv``: ``[C, H]`` with ``C = 2*key_dim + value_dim``
        ``in_proj_z``:   ``[VD, H]``  (VD = value_dim = Hv*Dv)
        ``in_proj_a``:   ``[Hv, H]``   ``in_proj_b``: ``[Hv, H]``
        ``A_log``:       ``[Hv]`` fp32   ``dt_bias``: ``[Hv]`` fp32

    ``layout`` selects one persistent layout at load time. It overrides
    ``ZEUS_QWEN35_GDN_PROJECTION`` when supplied. The default is
    ``head_aligned`` for the exact 9B shape and ``balanced`` for other shapes.
    The former supports single-token decode (and an empty batch); select
    ``balanced`` before loading weights for multi-token execution.

    Returns one partitioned LocalMem weight, never a second layout sidecar.
    """
    from torch_zeus.zeus import local_memory as lm

    C, H = (int(v) for v in in_proj_qkv.shape)
    VD = int(in_proj_z.shape[0])
    Hv = int(in_proj_a.shape[0])
    dev, dt = in_proj_qkv.device, in_proj_qkv.dtype
    for name, tensor in (
        ("in_proj_qkv", in_proj_qkv),
        ("in_proj_z", in_proj_z),
        ("in_proj_a", in_proj_a),
        ("in_proj_b", in_proj_b),
    ):
        assert (
            tensor.dtype == torch.bfloat16
            and tensor.is_contiguous()
            and tensor.device == dev
        ), f"{name} must be contiguous bf16 on in_proj_qkv.device"
    assert tuple(int(v) for v in in_proj_z.shape) == (VD, H)
    assert tuple(int(v) for v in in_proj_a.shape) == (Hv, H)
    assert tuple(int(v) for v in in_proj_b.shape) == (Hv, H)
    assert Hv <= INPUT_BLOCK_N, f"Hv={Hv} must fit one {INPUT_BLOCK_N} block"
    assert VD % Hv == 0, (VD, Hv)
    Dv = VD // Hv
    key_dim2 = C - VD
    assert key_dim2 > 0 and key_dim2 % 2 == 0, (
        f"in_proj_qkv rows C={C} must be 2*key_dim + value_dim with value_dim={VD}"
    )

    meta = (C, VD, Hv, Dv, H)
    if layout is None:
        layout = os.environ.get(
            _PROJECTION_ENV,
            "head_aligned" if meta == _HEAD_ALIGNED_META else "balanced",
        )
    if layout not in ("balanced", "head_aligned"):
        raise ValueError(f"{_PROJECTION_ENV}/layout must be balanced or head_aligned, got {layout!r}")
    if layout == "head_aligned" and meta != _HEAD_ALIGNED_META:
        raise ValueError("head_aligned GDN projection requires the exact 9B input geometry")
    assert int(A_log.reshape(-1).numel()) == Hv, (
        f"A_log must be [Hv={Hv}], got {tuple(A_log.shape)}"
    )
    assert int(dt_bias.reshape(-1).numel()) == Hv, (
        f"dt_bias must be [Hv={Hv}], got {tuple(dt_bias.shape)}"
    )
    a_exp_host = torch.exp(A_log.reshape(-1).float()).contiguous()
    dt_host = dt_bias.reshape(-1).float().contiguous()
    if layout == "head_aligned":
        w = pack_head_aligned(in_proj_qkv, in_proj_z, in_proj_a, in_proj_b)
        w._gdn_in_meta = meta
        w._gdn_in_gate = (dt_host, a_exp_host)
        w._gdn_in_layout = layout
        return w

    # The balanced layout is valid for arbitrary H. The GEMM K loop uses
    # boundary checks for a final partial K tile; dispatch selects BK=2048
    # when possible and BK=1024 otherwise.
    # Equalize padded GEMM work, including two narrow gate tiles on core1.
    q_total, z_total = _pad_input_block_n(C), _pad_input_block_n(VD)
    q_split = min(q_total, _pad_input_block_n((q_total + z_total + 2 * INPUT_BLOCK_N + 1) // 2))
    q_tail = _pad_input_block_n(max(0, C - q_split))
    balanced_layout = (q_split, q_tail, z_total)
    n_per_core = max(q_split, q_tail + z_total + 2 * INPUT_BLOCK_N)

    def _slab(core: int) -> "torch.Tensor":
        slab = torch.zeros((n_per_core, H), dtype=dt, device=dev)
        if core == 0:
            live = min(q_split, C)
            slab[:live].copy_(in_proj_qkv[:live])
        else:
            live = max(0, C - q_split)
            slab[:live].copy_(in_proj_qkv[q_split:q_split + live])
            slab[q_tail:q_tail + VD].copy_(in_proj_z)
            gate_row = q_tail + z_total
            slab[gate_row:gate_row + Hv].copy_(in_proj_a)
            slab[gate_row + INPUT_BLOCK_N:gate_row + INPUT_BLOCK_N + Hv].copy_(in_proj_b)
        return slab

    cores = [
        lm.to_local_mem(_slab(i), kind="weight", Tr=1, Tc=1, num_cores=1, core_id=i)
        for i in range(CORE_NUM)
    ]
    w = lm.LocalMemTensor._make_partitioned(
        cores, original_shape=(CORE_NUM * n_per_core, H), partition="row")
    w._zeus_core_num = CORE_NUM
    lm.set_logical_shape(w, (CORE_NUM * n_per_core, H))

    # Keep gate vectors on HOST; the wrapper moves them to hidden's device so the
    # Gmem pointers are 4KB-aligned (packed weights here may live on host).
    w._gdn_in_meta = meta
    w._gdn_in_gate = (dt_host, a_exp_host)
    w._gdn_in_layout = layout
    w._gdn_in_balanced_layout = balanced_layout
    return w


def _gate_dev_buffers(w, dt_host, a_exp_host, Hv, device):
    """Gate vectors (dt_bias, exp(A_log)) on ``device``, cached per device on ``w``.

    They are fixed pack-time values, so the host→device copy runs once (first
    eager call / graph warmup).  A fresh ``torch.empty(...).copy_(host)`` each
    call would issue a capture-unsafe host→device copy inside a captured region.
    """

    cache = getattr(w, "_gdn_in_gate_dev", None)
    if cache is None:
        cache = {}
        w._gdn_in_gate_dev = cache
    pair = cache.get(device)
    if pair is None:
        dt_dev = torch.empty(Hv, dtype=torch.float32, device=device)
        dt_dev.copy_(dt_host)
        a_exp_dev = torch.empty(Hv, dtype=torch.float32, device=device)
        a_exp_dev.copy_(a_exp_host)
        pair = (dt_dev, a_exp_dev)
        cache[device] = pair
    return pair


def linear_bf16_gdn_in(hidden, w, *, out: Optional[Tuple] = None,
                       enable_jit: bool = True, _fusion=None):
    """Run the fused GDN input kernel.

    Returns ``(mixed_qkv[M,C] bf16, g[M,Hv] fp32, z[M,VD] bf16, beta[M,Hv] fp32)``
    — the decay gate and beta are both fused in-kernel, so no separate
    ``fused_kda_gate`` / sigmoid launch is needed.
    """

    assert (
        hidden.ndim == 2
        and hidden.dtype == torch.bfloat16
        and hidden.is_contiguous()
    )
    assert torch.zeus.local_memory.is_local_mem_tensor(w)
    meta = getattr(w, "_gdn_in_meta", None)
    gate = getattr(w, "_gdn_in_gate", None)
    assert meta is not None and gate is not None, \
        "w must come from linear_bf16_gdn_in.pack"
    # Older packs also carried obsolete row-split fields after the shape.
    C, VD, Hv, Dv, H = meta[:5]
    dt_host, a_exp_host = gate
    M, Hin = (int(v) for v in hidden.shape)
    assert Hin == H, (Hin, H)
    # Only pack() reads the environment. Forward consumes the selected layout
    # as-is and never allocates/reorders a fallback weight inside graph capture.
    layout = getattr(w, "_gdn_in_layout", "balanced")
    if layout not in ("balanced", "head_aligned"):
        raise ValueError(f"Unknown packed GDN input layout: {layout!r}")
    if layout == "head_aligned":
        if tuple(meta[:5]) != _HEAD_ALIGNED_META:
            raise ValueError("head_aligned GDN weight has incompatible metadata")
        if M not in (0, 1):
            raise ValueError(
                "head_aligned GDN projection supports single-token decode only; "
                "load weights with layout='balanced' or "
                f"{_PROJECTION_ENV}=balanced for multi-token execution"
            )

    dt_dev, a_exp_dev = _gate_dev_buffers(w, dt_host, a_exp_host, Hv, hidden.device)

    if out is None:
        qkv = torch.empty((M, C), dtype=torch.bfloat16, device=hidden.device)
        g = torch.empty((M, Hv), dtype=torch.float32, device=hidden.device)
        z = torch.empty((M, VD), dtype=torch.bfloat16, device=hidden.device)
        beta = torch.empty((M, Hv), dtype=torch.float32, device=hidden.device)
    else:
        qkv, g, z, beta = out
        expected = (
            (qkv, (M, C), torch.bfloat16, "qkv"),
            (g, (M, Hv), torch.float32, "g"),
            (z, (M, VD), torch.bfloat16, "z"),
            (beta, (M, Hv), torch.float32, "beta"),
        )
        for tensor, shape, dtype, name in expected:
            assert (
                tuple(tensor.shape) == shape
                and tensor.dtype == dtype
                and tensor.is_contiguous()
                and tensor.device == hidden.device
            ), (
                f"linear_bf16_gdn_in: {name} must be contiguous "
                f"{str(dtype).removeprefix('torch.')} {shape} on hidden.device"
            )

    if M == 0:
        return qkv, g, z, beta

    if layout == "head_aligned":
        launch_or_prepare(sgl_qw35_gdn_head_aligned_kernel, (CORE_NUM,), _fusion,
            hidden, w, qkv, z, g, beta, dt_dev, a_exp_dev,
            CORE_NUM=CORE_NUM, zeus_enable_jit=enable_jit, zeus_strict=True)
        return qkv, g, z, beta

    balanced_layout = getattr(w, "_gdn_in_balanced_layout", None)
    assert balanced_layout is not None, "packed weights must carry balanced layout"
    qkv_pc, _, z_pc = balanced_layout
    bk = BLOCK_K if H % BLOCK_K == 0 else 1024
    launch_or_prepare(sgl_linear_bf16_gdn_in_kernel, (CORE_NUM,), _fusion,
        hidden, w, qkv, z, g, beta, dt_dev, a_exp_dev,
        M, H, C, VD, Hv, qkv_pc, z_pc,
        CORE_NUM=CORE_NUM,
        BLOCK_M=1 if H == 4096 and M == 1 else BLOCK_M,
        BLOCK_N=INPUT_BLOCK_N, BLOCK_K=bk,
        WEIGHT_ROW_ALIGN=WEIGHT_ROW_ALIGN,
        H_STATIC=H if H % BLOCK_K == 0 else 0,
        RESIDENT_H4096=(H == 4096 and M in (1, 2)),
        PROJECTION_TILES=4 if H == 4096 and M == 1 else 2,
        zeus_enable_jit=enable_jit,
        zeus_strict=True,
    )
    return qkv, g, z, beta


linear_bf16_gdn_in.pack = pack_gdn_input_projection


@triton.jit
def sgl_qw35_gdn_head_aligned_kernel(X, W, QKV, Z, G, BETA, DT, AE,
                                    CORE_NUM: tl.constexpr):
    core = tl.program_id(0)
    weight = tl.load(W + core).to(tl.pointer_type(tl.bfloat16))
    ap = tl.make_block_ptr(X, (1, 4096), (4096, 1), (0, 0), (1, 2048), (1, 0))
    a0 = tl.load(ap)
    a1 = tl.load(tl.advance(ap, (0, 2048)))
    for segment in tl.static_range(4):
        if segment == 0:
            rows = 1024
            slab = 0
            offset = core * 1024
        elif segment == 1:
            rows = 1024
            slab = 1024
            offset = 2048 + core * 1024
        elif segment == 2:
            rows = 2048
            slab = 2048
            offset = 4096 + core * 2048
        else:
            rows = 2048
            slab = 4096
            offset = core * 2048
        for block in tl.range(rows // 512):
            wp = tl.make_block_ptr(weight + (slab + block * 512) * 4096,
                (512, 4096), (4096, 1), (0, 0), (512, 2048), (1, 0))
            value = _gdn_project_resident_pair(a0, a1, wp, 2048).to(tl.bfloat16)
            if segment == 3:
                dst = tl.make_block_ptr(Z, (1, 4096), (4096, 1),
                    (0, offset + block * 512), (1, 512), (1, 0))
            else:
                dst = tl.make_block_ptr(QKV, (1, 8192), (8192, 1),
                    (0, offset + block * 512), (1, 512), (1, 0))
            tl.store(dst, value)
    wp = tl.make_block_ptr(weight + 6144 * 4096,
        (128, 4096), (4096, 1), (0, 0), (128, 2048), (1, 0))
    raw = _gdn_project_resident_pair(a0, a1, wp, 2048)
    a = tl.zeus.sram_subview(raw, (0, 0), (1, 16))
    b = tl.zeus.sram_subview(raw, (0, 16), (1, 16))
    dt = tl.load(tl.make_block_ptr(DT, (1, 32), (32, 1), (0, core * 16), (1, 16), (1, 0)))
    ae = tl.load(tl.make_block_ptr(AE, (1, 32), (32, 1), (0, core * 16), (1, 16), (1, 0)))
    g = -ae * tl.zeus.softplus(a + dt)
    beta = tl.zeus.sigmoid(b, approx='fast', seg_num=64)
    tl.store(tl.make_block_ptr(G, (1, 32), (32, 1), (0, core * 16), (1, 16), (1, 0)), g)
    tl.store(tl.make_block_ptr(BETA, (1, 32), (32, 1), (0, core * 16), (1, 16), (1, 0)), beta)


def pack_head_aligned(qkv, z, a, b):
    """Build the sole B1 weight pack from already validated 9B matrices."""
    from torch_zeus.zeus import local_memory as lm
    slabs = []
    for core in range(2):
        slab = torch.zeros((6272, 4096), dtype=torch.bfloat16, device=qkv.device)
        slab[:1024] = qkv[core*1024:(core+1)*1024]
        slab[1024:2048] = qkv[2048+core*1024:2048+(core+1)*1024]
        slab[2048:4096] = qkv[4096+core*2048:4096+(core+1)*2048]
        slab[4096:6144] = z[core*2048:(core+1)*2048]
        slab[6144:6160] = a[core*16:(core+1)*16]
        slab[6160:6176] = b[core*16:(core+1)*16]
        slabs.append(lm.to_local_mem(slab, kind='weight', Tr=1, Tc=1,
                                     num_cores=1, core_id=core))
    weight = lm.LocalMemTensor._make_partitioned(slabs, original_shape=(12544, 4096), partition='row')
    weight._zeus_core_num = 2
    lm.set_logical_shape(weight, (12544, 4096))
    return weight


# Indexed convolution and recurrent update

@triton.jit
def _kda_conv_col(
    x_ptr, w_ptr, b_ptr, s_ptr,
    n, slot, ch,
    N, N_pool, C3,
    HAS_BIAS: tl.constexpr,
    SILU: tl.constexpr,
    KERNEL_WIDTH: tl.constexpr,
    W: tl.constexpr,
    HW_SIGMOID: tl.constexpr,
):
    """One decode-step causal conv1d column for ``W`` channels at base ``ch``.

    Returns the post-activation fp32 tile ``[1, W, 1]`` (channels on axis 1) and
    updates ``conv_state`` (left-shift + append) in place. The conv math matches
    ``causal_conv1d_update_split_indexed`` byte for byte with the tap on axis 2;
    the SiLU sigmoid is selected by ``HW_SIGMOID`` (see the module docstring).

    Descriptor-width contract (Zeus gen-1 hardware, see Zeus3Simulator
    ``dev_docs/94`` section 2): a block pointer's axes land in the BR descriptor as
    ``[N, H, W, C]`` with N 8 / H 12 / W 12 / C 20 bits, and the tile position on
    each axis (``PIW`` ...) has the same width. ``C3 = 3 * H * Dk`` is 6144 at
    ``H=16 / Dk=128`` and 24576 in production, so the earlier
    ``shape=(N_pool, C3, Ks)`` views put ``C3`` in the 12-bit ``SW`` (wrapping to
    ``C3 mod 4096`` and collapsing the pool-slot stride) and the v-stream channel
    base ``2P + h*Dk >= 4096`` in the 12-bit ``PIW``. Every view here is therefore
    a fully static ``(1, W, taps)`` box -- ``W = Dk <= 128`` on the W axis, the
    tap extent on the 20-bit C axis -- and every dynamic term (the
    ``(row, channel)`` element offset) plus the tap index is folded into the
    64-bit base pointer, with the block-pointer ``offsets`` left at ``(0, 0, 0)``.
    With all view sizes compile-time constants the compiler classifies the
    pointer offset as ``EffectivelyStaticSizes`` and emits it as the descriptor's
    byte start address (``dynamicByteOffset``), not as a tile position, so no
    field ever has to hold more than ``W`` or ``KERNEL_WIDTH``. The RTL adds that
    start address as a plain 44-bit byte term
    (``inst518_staddr_cal.v:354-361``), so a tap folded into the base reaches
    exactly the address the old ``PIC`` term did. Two forms that do NOT work,
    so nobody re-tries them: a static non-zero tap ``offsets=(0, 0, j)`` over the
    dynamic base is rejected by the ReinterpretCastToSubview lowering (the
    subview result type is inferred with a static layout offset while the
    source carries a dynamic one); and a static-shape view with *dynamic*
    ``offsets`` is clipped by the boundary guard (dev_docs/94 section 10.y).

    The per-head access pattern is unchanged: the tile covers exactly channels
    ``[ch, ch + W)`` of token ``n`` / pool slot ``slot``, and ``ch + W <= C3``
    (``ch = h*Dk``, ``h < H``) and ``slot < N_pool`` are guaranteed by the caller,
    so the former ``boundary_check`` could never trigger and is dropped.
    """
    Ks: tl.constexpr = KERNEL_WIDTH - 1

    # Element offsets folded into the base pointer (see the docstring); the
    # tap index is added to these bases at each use.
    x_base = x_ptr + (n * C3 + ch)
    b_base = b_ptr + ch
    w_base = w_ptr + ch * KERNEL_WIDTH
    s_base = s_ptr + (slot * C3 + ch) * Ks

    x_tile = tl.load(
        tl.make_block_ptr(
            base=x_base, shape=(1, W, 1), strides=(W, 1, 1),
            offsets=(0, 0, 0), block_shape=(1, W, 1), order=(2, 1, 0),
        ),
    ).to(tl.float32)

    if HAS_BIAS:
        acc = tl.load(
            tl.make_block_ptr(
                base=b_base, shape=(1, W, 1), strides=(W, 1, 1),
                offsets=(0, 0, 0), block_shape=(1, W, 1), order=(2, 1, 0),
            ),
        ).to(tl.float32)
    else:
        acc = tl.zeros((1, W, 1), dtype=tl.float32)

    for j in tl.static_range(Ks):
        s_j = tl.load(
            tl.make_block_ptr(
                base=s_base + j, shape=(1, W, Ks), strides=(W * Ks, Ks, 1),
                offsets=(0, 0, 0), block_shape=(1, W, 1), order=(2, 1, 0),
            ),
        ).to(tl.float32)
        w_j = tl.load(
            tl.make_block_ptr(
                base=w_base + j, shape=(1, W, KERNEL_WIDTH),
                strides=(W * KERNEL_WIDTH, KERNEL_WIDTH, 1),
                offsets=(0, 0, 0), block_shape=(1, W, 1), order=(2, 1, 0),
            ),
        ).to(tl.float32)
        acc = acc + s_j * w_j

        # The production K=4 path shifts [state1, state2] with one aligned
        # block transfer below. Preserve the generic K=2/3/5 public ABI with
        # the original individual stores.
        if KERNEL_WIDTH != 4:
            if j >= 1:
                tl.store(
                    tl.make_block_ptr(
                        base=s_base + (j - 1), shape=(1, W, Ks),
                        strides=(W * Ks, Ks, 1),
                        offsets=(0, 0, 0),
                        block_shape=(1, W, 1), order=(2, 1, 0),
                    ),
                    s_j.to(tl.bfloat16),
                )

    w_last = tl.load(
        tl.make_block_ptr(
            base=w_base + (KERNEL_WIDTH - 1), shape=(1, W, KERNEL_WIDTH),
            strides=(W * KERNEL_WIDTH, KERNEL_WIDTH, 1),
            offsets=(0, 0, 0), block_shape=(1, W, 1), order=(2, 1, 0),
        ),
    ).to(tl.float32)
    acc = acc + x_tile * w_last

    if SILU:
        if HW_SIGMOID:
            # Zeus's 64-segment Method-1 hardware approximation: one intrinsic,
            # but it is what makes this op differ from the CUDA reference.
            acc = acc * tl.zeus.sigmoid(acc, approx="fast", seg_num=64)
        else:
            acc = acc / (1.0 + tl.exp(-acc))

    if KERNEL_WIDTH == 4:
        # Keep this as an aligned block copy. Splitting a two-wide FP32
        # compute tile would expose its second lane at base+4 and violate the
        # Zeus L2 16-byte BR alignment contract.
        state12 = tl.load(
            tl.make_block_ptr(
                base=s_base + 1, shape=(1, W, Ks),
                strides=(W * Ks, Ks, 1),
                offsets=(0, 0, 0), block_shape=(1, W, 2),
                order=(2, 1, 0),
            ),
        )
        tl.store(
            tl.make_block_ptr(
                base=s_base, shape=(1, W, Ks),
                strides=(W * Ks, Ks, 1),
                offsets=(0, 0, 0), block_shape=(1, W, 2),
                order=(2, 1, 0),
            ),
            state12,
        )

    # Append the new token to the end of the rolling window.
    tl.store(
        tl.make_block_ptr(
            base=s_base + (Ks - 1), shape=(1, W, Ks), strides=(W * Ks, Ks, 1),
            offsets=(0, 0, 0), block_shape=(1, W, 1), order=(2, 1, 0),
        ),
        x_tile.to(tl.bfloat16),
    )
    return acc


# Triton-JIT ``fused_conv_recurrent_gdn_indexed`` — GDN chain step 2.
#
# Fuses the decode-step causal short conv with the Gated-DeltaNet recurrent update
# into a single launch, for the **native GVA layout** Qwen3.5 / Qwen3.6 ship:
#
#     x            [N, C]  bf16   C = 2*key_dim + value_dim  (q | k | v, unequal)
#     conv_state   [N_pool, C, K-1] bf16, in place
#     g            [N, Hv]  fp32   per-head SCALAR log-decay
#     beta         [N, Hv]  fp32
#     state_pool   [N_pool, Hv, Dk, Dv] fp32, in place
#     ->  o        [N, Hv, Dv] bf16
#
# GDN vs KDA — the two deltas
# ---------------------------
# 1. **Decay rank.** KDA carries a per-K-channel decay ``g[N, H, Dk]`` and applies
#    ``S *= exp(g)[:, None]``; GDN carries one scalar per head and applies
#    ``S *= exp(g)``.  The recurrence is otherwise identical term for term, which
#    is why the KDA op can serve GDN if the caller materializes ``Dk`` copies of
#    the scalar.  This op consumes the scalar directly, saving that ``Dk``x fp32
#    traffic (and the broadcast buffer) entirely.
# 2. **Grouped value attention.** ``num_v_heads = kv_group * num_k_heads`` (2x for
#    Qwen3.6: 16 key heads, 32 value heads).  q/k live on key heads, v and the
#    state live on value heads.  HF/sglang model code handles this by
#    ``repeat_interleave``-ing q/k after the conv.
#
#    This kernel instead **convolves each key head's q/k exactly once** and reuses
#    the L2-normalized result across the ``kv_group`` value heads in that group.
#    That is where the native layout pays off versus expanding q/k to ``Hv`` heads
#    up front: the conv and its rolling state stay at ``C`` channels instead of
#    ``3*value_dim`` (8192 vs 12288 for Qwen3.6), and the q/k conv + l2norm run
#    once per group instead of ``kv_group`` times.
#
#    Correctness note: the conv state advance is a read-modify-write, so a q/k
#    channel must be convolved **once per token**.  Sharing the result across the
#    group is therefore not merely an optimization — recomputing it per value head
#    would shift the rolling window twice.
#
# Core split — BY KEY HEAD:
#
#     k_heads_per_core = cdiv(Hk, CORE_NUM)
#     core c owns key heads [c*kpc, (c+1)*kpc), hence q channels
#     [b*Dk, e*Dk), k channels [KD + b*Dk, KD + e*Dk), v channels
#     [2*KD + b*kv_group*Dv, 2*KD + e*kv_group*Dv) and state head slabs
#     [b*kv_group, e*kv_group) — all disjoint across cores, no sync.
#
# Scope: strict decode geometry only (``T == N``, one new token per row, token n
# addresses conv/rec pool slot ``cache_indices[n]``).  Dk == Dv <= 128; the tile
# width IS the actual head dim (constexpr), so 64/72/128 ride an exact-width VP
# tile with boundary_check guarding any tail.
#
# The generic conv column helper is shared verbatim with the KDA op.  The Q007
# production fast path uses an equivalent contiguous K=4 block load and preserves
# the same bf16 round-trip before the recurrent math and the same aligned window
# shift.

#!/usr/bin/env python3


MAX_HEAD_DIM = 128      # Dk, Dv must be <= this (exact-width VP tile, no padding)

# Q007 Qwen3.6-35B TP4 constants retain the validated DV64 tile. Structurally
# compatible K4/D128 profiles use DV64 except calibrated full-Dv profiles.
Q007_CHANNELS = 2048
Q007_KEY_DIM = 512
Q007_KEY_HEADS = 4
Q007_VALUE_HEADS = 8
Q007_HEAD_DIM = 128
Q007_KERNEL_WIDTH = 4
Q007_DV_BLOCK = 64
QWEN08B_DV_BLOCK = 128


@triton.jit
def _gdn_conv_col_k4_block(
    x_ptr, w_ptr, b_ptr, s_ptr,
    n, slot, ch,
    N, N_pool, C,
    HAS_BIAS: tl.constexpr,
    SILU: tl.constexpr,
    W: tl.constexpr,
    HW_SIGMOID: tl.constexpr,
    TAP_MAJOR: tl.constexpr = False,
    OPTIMIZE_TILES: tl.constexpr = False,
    TUNED_STATE: tl.constexpr = False,
):
    """K=4 conv column with one contiguous history/weight block load.

    The generic shared helper issues one load per history tap.  Qwen3.6 always
    uses K=4, where the three history taps are contiguous in both tensors.  A
    single ``[W, 3]`` load plus a reduction exposes larger transfers and removes
    the static tap loop while preserving the same state shift and bf16
    round-trip contract.  Other kernel widths keep using the generic helper.
    """
    # Fold valid tile coordinates into pointers only for calibrated profiles.
    # The default descriptors retain the upstream path and its performance.
    if OPTIMIZE_TILES:
        x_base = x_ptr + n * C + ch
        x_shape = (1, W, 1)
        x_strides = (W, 1, 1)
        x_pos = (0, 0, 0)
        weight_base = w_ptr + ch * 4
        weight_shape = (1, W, 4)
        weight_strides = (W * 4, 4, 1)
        weight_pos = (0, 0, 0)
        current_weight_base = weight_base + 3
        current_weight_pos = (0, 0, 0)
    else:
        x_base = x_ptr
        x_shape = (N, C, 1)
        x_strides = (C, 1, 1)
        x_pos = (n, ch, 0)
        weight_base = w_ptr
        weight_shape = (1, C, 4)
        weight_strides = (0, 4, 1)
        weight_pos = (0, ch, 0)
        current_weight_base = w_ptr
        current_weight_pos = (0, ch, 3)
    x_tile = tl.load(
        tl.make_block_ptr(
            base=x_base, shape=x_shape, strides=x_strides,
            offsets=x_pos, block_shape=(1, W, 1), order=(2, 1, 0),
        ),
        boundary_check=(0, 1, 2), padding_option="zero",
    ).to(tl.float32)

    if HAS_BIAS:
        acc = tl.load(
            tl.make_block_ptr(
                base=b_ptr, shape=(1, C, 1), strides=(0, 1, 1),
                offsets=(0, ch, 0), block_shape=(1, W, 1), order=(2, 1, 0),
            ),
            boundary_check=(1,), padding_option="zero",
        ).to(tl.float32)
    else:
        acc = tl.zeros((1, W, 1), dtype=tl.float32)

    # Keep math shared; only the physical history axes and tile shape differ.
    if TAP_MAJOR:
        state_shape = (N_pool, 3, C)
        state_strides = (3 * C, C, 1)
        history_pos = (slot, 0, ch)
        history_tile: tl.constexpr = (1, 3, W)
        shift_pos = (slot, 1, ch)
        shift_tile: tl.constexpr = (1, 2, W)
        current_pos = (slot, 2, ch)
        current_tile: tl.constexpr = (1, 1, W)
    else:
        state_shape = (N_pool, C, 3)
        state_strides = (C * 3, 3, 1)
        history_pos = (slot, ch, 0)
        history_tile: tl.constexpr = (1, W, 3)
        shift_pos = (slot, ch, 1)
        shift_tile: tl.constexpr = (1, W, 2)
        current_pos = (slot, ch, 2)
        current_tile: tl.constexpr = (1, W, 1)
    history_base = s_ptr
    shift_base = s_ptr
    current_base = s_ptr
    if OPTIMIZE_TILES:
        if TAP_MAJOR:
            history_base = s_ptr + slot * 3 * C + ch
            # Retain C: it is the physical pitch between adjacent taps.
            state_shape = (1, 3, C)
            shift_base = history_base + C
            current_base = history_base + 2 * C
        else:
            history_base = s_ptr + (slot * C + ch) * 3
            state_shape = (1, W, 3)
            state_strides = (W * 3, 3, 1)
            shift_base = history_base + 1
            current_base = history_base + 2
        history_pos = (0, 0, 0)
        shift_pos = (0, 0, 0)
        current_pos = (0, 0, 0)
    history = tl.load(
        tl.make_block_ptr(
            base=history_base, shape=state_shape, strides=state_strides,
            offsets=history_pos, block_shape=history_tile, order=(2, 1, 0),
        ),
        boundary_check=(0, 1, 2), padding_option="zero",
    )
    if TAP_MAJOR:
        history = tl.permute(history, (0, 2, 1))
    history = history.to(tl.float32)
    history_weight = tl.load(
        tl.make_block_ptr(
            base=weight_base, shape=weight_shape, strides=weight_strides,
            offsets=weight_pos, block_shape=(1, W, 3), order=(2, 1, 0),
        ),
        boundary_check=(1,), padding_option="zero",
    ).to(tl.float32)
    current_weight = tl.load(
        tl.make_block_ptr(
            base=current_weight_base, shape=weight_shape, strides=weight_strides,
            offsets=current_weight_pos, block_shape=(1, W, 1), order=(2, 1, 0),
        ),
        boundary_check=(1,), padding_option="zero",
    ).to(tl.float32)

    if OPTIMIZE_TILES and TUNED_STATE:
        partial = tl.sum(history * history_weight, axis=2, keep_dims=True)
        acc = tl.reshape(acc, (1, 1, W)) + tl.reshape(partial, (1, 1, W))
        acc = acc + tl.reshape(x_tile, (1, 1, W)) * tl.reshape(current_weight, (1, 1, W))
    else:
        acc = acc + tl.sum(history * history_weight, axis=2, keep_dims=True)
        acc = acc + x_tile * current_weight

    if SILU:
        if HW_SIGMOID:
            acc = acc * tl.zeus.sigmoid(acc, approx="fast", seg_num=64)
        else:
            acc = acc / (1.0 + tl.exp(-acc))

    if OPTIMIZE_TILES and TUNED_STATE and not TAP_MAJOR:
        tap = tl.arange(0, 3).to(tl.float32)
        first = tl.maximum(1.0 - tl.abs(tap - 0.0), 0.0)[None, None, :]
        second = tl.maximum(1.0 - tl.abs(tap - 1.0), 0.0)[None, None, :]
        third = tl.maximum(1.0 - tl.abs(tap - 2.0), 0.0)[None, None, :]
        s1 = tl.sum(history * second, axis=2, keep_dims=True)
        s2 = tl.sum(history * third, axis=2, keep_dims=True)
        window = (s1 * first + s2 * second + x_tile * third).to(tl.bfloat16)
        tl.store(tl.make_block_ptr(history_base, state_shape, state_strides,
                 history_pos, history_tile, (2, 1, 0)), window)
    else:
        state12 = tl.load(
            tl.make_block_ptr(
                base=shift_base, shape=state_shape, strides=state_strides,
                offsets=shift_pos, block_shape=shift_tile, order=(2, 1, 0),
            ),
            boundary_check=(0, 1, 2), padding_option="zero",
        )
        tl.store(
            tl.make_block_ptr(
                base=history_base, shape=state_shape, strides=state_strides,
                offsets=history_pos, block_shape=shift_tile, order=(2, 1, 0),
            ),
            state12,
            boundary_check=(0, 1, 2),
        )
        tl.store(
            tl.make_block_ptr(
                base=current_base, shape=state_shape, strides=state_strides,
                offsets=current_pos, block_shape=current_tile, order=(2, 1, 0),
            ),
            tl.reshape(x_tile.to(tl.bfloat16), current_tile),
            boundary_check=(0, 1, 2),
        )
    return tl.reshape(acc, (1, W, 1))


@triton.jit
def _round_bf16_f32(x):
    """``x`` rounded to bf16 precision, kept as an fp32 tile (Veltkamp split:
    ``c = x * (2**16 + 1); hi = c - (c - x)`` keeps the top 8 significant bits,
    rounded to nearest).  Integer bit ops do not lower on the VP."""
    c = x * 65537.0
    return c - (c - x)


@triton.jit
def _vp(x, NUM_VP: tl.constexpr):
    """Spread the VP op that produces ``x`` over NUM_VP vector cores.

    VCS shows every VP instruction of this kernel landing on VP0 while each NPU
    core has four; the recurrent update's full-tile elementwise ops are the
    kernel's largest cost.  ``vp_hint`` is a pure executor hint (no runtime
    semantics), so it is applied only to elementwise ops: reductions keep their
    single-executor order and results stay bit-identical.
    """
    if NUM_VP == 1:
        return x
    else:
        return ztl.vp_hint(x, num_vp=NUM_VP)


@triton.jit
def _gdn_conv_col_flat_state(
    x_ptr, w_ptr, b_ptr, s_ptr,
    n, slot, ch,
    N, N_pool, C3,
    HAS_BIAS: tl.constexpr,
    SILU: tl.constexpr,
    W: tl.constexpr,
    HW_SIGMOID: tl.constexpr,
    LANE: tl.constexpr = 0,
):
    """``_kda_conv_col`` for K=4 with the state advance written as ONE flat row.

    VCS (2026-09-21, Qwen3.6 TP2 GDN decode) showed conv-state stores costing
    ~0.18 us per *channel row*, however they are batched: the state layout is
    ``[C, 3]`` bf16, so a ``[W, 2]`` or ``[W, 1]`` block is W rows of 4 or 2
    bytes, each a sub-128 B partial write.  The generic helper issues two such
    stores per column (plus a reload of taps 1..2); for Qwen3.6 that is 32
    stores and ~600 us per launch.

    Channels ``[ch, ch + W)`` of one pool slot are contiguous (``W * 3`` bf16),
    so the new window ``[s1, s2, x]`` is assembled in registers, flattened to a
    single ``[1, 1, 3W]`` row and written with one store -- whole 128 B lines
    whenever ``ch`` is a multiple of 128 (768 B per 128-channel head).

    Loads and conv arithmetic are ``_kda_conv_col``'s, tap for tap in the same
    order, and every stored value is the same bf16, so outputs and state match
    it exactly.
    """
    x_base = x_ptr + (n * C3 + ch)
    b_base = b_ptr + ch
    w_base = w_ptr + ch * 4
    s_base = s_ptr + (slot * C3 + ch) * 3

    x_tile = tl.load(
        tl.make_block_ptr(
            base=x_base, shape=(1, W, 1), strides=(W, 1, 1),
            offsets=(0, 0, 0), block_shape=(1, W, 1), order=(2, 1, 0),
        ),
    ).to(tl.float32)
    if HAS_BIAS:
        acc = tl.load(
            tl.make_block_ptr(
                base=b_base, shape=(1, W, 1), strides=(W, 1, 1),
                offsets=(0, 0, 0), block_shape=(1, W, 1), order=(2, 1, 0),
            ),
        ).to(tl.float32)
    else:
        acc = tl.zeros((1, W, 1), dtype=tl.float32)

    s0 = tl.load(tl.make_block_ptr(
        base=s_base + 0, shape=(1, W, 3), strides=(W * 3, 3, 1),
        offsets=(0, 0, 0), block_shape=(1, W, 1), order=(2, 1, 0),
    ))
    s1 = tl.load(tl.make_block_ptr(
        base=s_base + 1, shape=(1, W, 3), strides=(W * 3, 3, 1),
        offsets=(0, 0, 0), block_shape=(1, W, 1), order=(2, 1, 0),
    ))
    s2 = tl.load(tl.make_block_ptr(
        base=s_base + 2, shape=(1, W, 3), strides=(W * 3, 3, 1),
        offsets=(0, 0, 0), block_shape=(1, W, 1), order=(2, 1, 0),
    ))
    w0 = tl.load(tl.make_block_ptr(
        base=w_base + 0, shape=(1, W, 4), strides=(W * 4, 4, 1),
        offsets=(0, 0, 0), block_shape=(1, W, 1), order=(2, 1, 0),
    )).to(tl.float32)
    w1 = tl.load(tl.make_block_ptr(
        base=w_base + 1, shape=(1, W, 4), strides=(W * 4, 4, 1),
        offsets=(0, 0, 0), block_shape=(1, W, 1), order=(2, 1, 0),
    )).to(tl.float32)
    w2 = tl.load(tl.make_block_ptr(
        base=w_base + 2, shape=(1, W, 4), strides=(W * 4, 4, 1),
        offsets=(0, 0, 0), block_shape=(1, W, 1), order=(2, 1, 0),
    )).to(tl.float32)
    w3 = tl.load(tl.make_block_ptr(
        base=w_base + 3, shape=(1, W, 4), strides=(W * 4, 4, 1),
        offsets=(0, 0, 0), block_shape=(1, W, 1), order=(2, 1, 0),
    )).to(tl.float32)

    acc = acc + s0.to(tl.float32) * w0
    acc = acc + s1.to(tl.float32) * w1
    acc = acc + s2.to(tl.float32) * w2
    acc = acc + x_tile * w3

    if LANE:
        # LANE=1 returns [1, 1, W]: the SiLU and everything after it run on one
        # lane-dense row.  On [1, W, 1] -- one element per VP row -- VCS
        # (T2-007) timed the SiLU at ~10.8 us per column; the transpose is a
        # single DT op and moves values without touching them.
        acc = tl.reshape(acc, (1, 1, W))

    if SILU:
        if HW_SIGMOID:
            acc = acc * tl.zeus.sigmoid(acc, approx="fast", seg_num=64)
        else:
            acc = acc / (1.0 + tl.exp(-acc))

    # New window [s1, s2, x] per channel, laid out exactly as memory holds it.
    tap = tl.arange(0, 3).to(tl.float32)
    window = (
        s1.to(tl.float32) * tl.maximum(1.0 - tl.abs(tap - 0.0), 0.0)[None, None, :]
        + s2.to(tl.float32) * tl.maximum(1.0 - tl.abs(tap - 1.0), 0.0)[None, None, :]
        + x_tile * tl.maximum(1.0 - tl.abs(tap - 2.0), 0.0)[None, None, :]
    )
    tl.store(
        tl.make_block_ptr(
            base=s_base, shape=(1, 1, W * 3), strides=(W * 3, W * 3, 1),
            offsets=(0, 0, 0), block_shape=(1, 1, W * 3), order=(2, 1, 0),
        ),
        tl.reshape(window, (1, 1, W * 3)).to(tl.bfloat16),
    )
    return acc


@triton.jit
def _lane_col(base, W: tl.constexpr, STRIDE: tl.constexpr):
    """Load a ``[1, W, 1]`` channel column (element stride ``STRIDE``) and
    transpose it to a lane-dense ``[1, 1, W]`` row, still in storage dtype."""
    col = tl.load(tl.make_block_ptr(
        base=base, shape=(1, W, STRIDE), strides=(W * STRIDE, STRIDE, 1),
        offsets=(0, 0, 0), block_shape=(1, W, 1), order=(2, 1, 0),
    ))
    return col, tl.reshape(col, (1, 1, W))


@triton.jit
def _gdn_conv_col_lane8(
    x_ptr, w_ptr, b_ptr, s_ptr,
    n, slot, ch,
    N, N_pool, C3,
    HAS_BIAS: tl.constexpr,
    SILU: tl.constexpr,
    W: tl.constexpr,
    HW_SIGMOID: tl.constexpr,
):
    """K=4 conv column with every tap transposed to a lane-dense row.

    VCS T2-007: on ``[1, W, 1]`` tiles (one element per VP row) each cast/FMA
    costs ~0.8 us and the SiLU ~10.8 us -- ~23 us of VP per column.  This
    helper keeps ``_kda_conv_col``'s loads and its conv-state shift/append
    stores exactly, but moves each loaded tap to ``[1, 1, W]`` with one DT
    transpose (a pure data move) and does all arithmetic there, in the same
    tap order: acc = bias/0, + s0*w0, + s1*w1, + s2*w2, + x*w3, then SiLU.
    Returns ``[1, 1, W]`` fp32.
    """
    x_base = x_ptr + (n * C3 + ch)
    b_base = b_ptr + ch
    w_base = w_ptr + ch * 4
    s_base = s_ptr + (slot * C3 + ch) * 3

    x_raw, x_row = _lane_col(x_base, W, 1)
    if HAS_BIAS:
        _b_raw, b_row = _lane_col(b_base, W, 1)
        acc = b_row.to(tl.float32)
    else:
        acc = tl.zeros((1, 1, W), dtype=tl.float32)
    _s0c, s0 = _lane_col(s_base + 0, W, 3)
    _s1c, s1 = _lane_col(s_base + 1, W, 3)
    _s2c, s2 = _lane_col(s_base + 2, W, 3)
    _w0c, w0 = _lane_col(w_base + 0, W, 4)
    _w1c, w1 = _lane_col(w_base + 1, W, 4)
    _w2c, w2 = _lane_col(w_base + 2, W, 4)
    _w3c, w3 = _lane_col(w_base + 3, W, 4)

    acc = acc + s0.to(tl.float32) * w0.to(tl.float32)
    acc = acc + s1.to(tl.float32) * w1.to(tl.float32)
    acc = acc + s2.to(tl.float32) * w2.to(tl.float32)
    acc = acc + x_row.to(tl.float32) * w3.to(tl.float32)

    if SILU:
        if HW_SIGMOID == 2:
            # VCS: the exp/divide SiLU costs ~10.8 us per 128 channels whatever
            # the layout (~34 cycles/element).  "accurate" is the LUT sigmoid
            # with fp32 exponent/mantissa split -- not bit-identical to exp.
            acc = acc * tl.zeus.sigmoid(acc, approx="accurate")
        elif HW_SIGMOID:
            acc = acc * tl.zeus.sigmoid(acc, approx="fast", seg_num=64)
        else:
            acc = acc / (1.0 + tl.exp(-acc))

    # Conv-state shift + append, as _kda_conv_col does it for K=4.
    state12 = tl.load(tl.make_block_ptr(
        base=s_base + 1, shape=(1, W, 3), strides=(W * 3, 3, 1),
        offsets=(0, 0, 0), block_shape=(1, W, 2), order=(2, 1, 0),
    ))
    tl.store(tl.make_block_ptr(
        base=s_base, shape=(1, W, 3), strides=(W * 3, 3, 1),
        offsets=(0, 0, 0), block_shape=(1, W, 2), order=(2, 1, 0),
    ), state12)
    tl.store(tl.make_block_ptr(
        base=s_base + 2, shape=(1, W, 3), strides=(W * 3, 3, 1),
        offsets=(0, 0, 0), block_shape=(1, W, 1), order=(2, 1, 0),
    ), x_raw)
    return acc


@triton.jit
def _gdn_conv_col_lane_block(
    x_ptr, w_ptr, b_ptr, s_ptr,
    n, slot, ch,
    N, N_pool, C3,
    SILU: tl.constexpr,
    W: tl.constexpr,
    HW_SIGMOID: tl.constexpr,
    ONE_STORE: tl.constexpr = 0,
):
    """K=4, no bias: ``_gdn_conv_col_lane8`` with five loads instead of nine.

    The three history taps come in as one ``[1, W, 3]`` state block and one
    ``[1, W, 3]`` weight block (the ``_gdn_conv_col_k4_block`` pattern), their
    products are summed over the tap axis, and only that partial sum, the last
    weight tap and ``x`` are moved to lane-dense rows.  ``(s0*w0 + s1*w1) +
    s2*w2`` is ``_kda_conv_col``'s order when the tap reduction runs left to
    right; the exact-match test is what vouches for that.
    Returns ``[1, 1, W]`` fp32.
    """
    x_base = x_ptr + (n * C3 + ch)
    w_base = w_ptr + ch * 4
    s_base = s_ptr + (slot * C3 + ch) * 3

    x_raw, x_row = _lane_col(x_base, W, 1)
    hist = tl.load(tl.make_block_ptr(
        base=s_base, shape=(1, W, 3), strides=(W * 3, 3, 1),
        offsets=(0, 0, 0), block_shape=(1, W, 3), order=(2, 1, 0),
    )).to(tl.float32)
    w_hist = tl.load(tl.make_block_ptr(
        base=w_base, shape=(1, W, 4), strides=(W * 4, 4, 1),
        offsets=(0, 0, 0), block_shape=(1, W, 3), order=(2, 1, 0),
    )).to(tl.float32)
    _w3c, w3 = _lane_col(w_base + 3, W, 4)

    part = tl.sum(hist * w_hist, axis=2, keep_dims=True)          # [1, W, 1]
    acc = tl.reshape(part, (1, 1, W))
    acc = acc + x_row.to(tl.float32) * w3.to(tl.float32)

    if SILU:
        if HW_SIGMOID == 2:
            # VCS: the exp/divide SiLU costs ~10.8 us per 128 channels whatever
            # the layout (~34 cycles/element).  "accurate" is the LUT sigmoid
            # with fp32 exponent/mantissa split -- not bit-identical to exp.
            acc = acc * tl.zeus.sigmoid(acc, approx="accurate")
        elif HW_SIGMOID:
            acc = acc * tl.zeus.sigmoid(acc, approx="fast", seg_num=64)
        else:
            acc = acc / (1.0 + tl.exp(-acc))

    if ONE_STORE:
        # New window [s1, s2, x] assembled as one [1, W, 3] tile and written
        # with a single block store.  VCS (v9) timed the two strided stores
        # below at 13-43 us each per column -- half the kernel's wall time.
        s1c = tl.load(tl.make_block_ptr(
            base=s_base + 1, shape=(1, W, 3), strides=(W * 3, 3, 1),
            offsets=(0, 0, 0), block_shape=(1, W, 1), order=(2, 1, 0),
        ))
        s2c = tl.load(tl.make_block_ptr(
            base=s_base + 2, shape=(1, W, 3), strides=(W * 3, 3, 1),
            offsets=(0, 0, 0), block_shape=(1, W, 1), order=(2, 1, 0),
        ))
        # One-hot composition (a select across the tap axis does not
        # legalize); each output is 1*value + 0 + 0, so the bf16 values are
        # stored unchanged.
        tap = tl.arange(0, 3).to(tl.float32)
        window = (
            s1c.to(tl.float32) * tl.maximum(1.0 - tl.abs(tap - 0.0), 0.0)[None, None, :]
            + s2c.to(tl.float32) * tl.maximum(1.0 - tl.abs(tap - 1.0), 0.0)[None, None, :]
            + x_raw.to(tl.float32) * tl.maximum(1.0 - tl.abs(tap - 2.0), 0.0)[None, None, :]
        )
        tl.store(tl.make_block_ptr(
            base=s_base, shape=(1, W, 3), strides=(W * 3, 3, 1),
            offsets=(0, 0, 0), block_shape=(1, W, 3), order=(2, 1, 0),
        ), window.to(tl.bfloat16))
    else:
        state12 = tl.load(tl.make_block_ptr(
            base=s_base + 1, shape=(1, W, 3), strides=(W * 3, 3, 1),
            offsets=(0, 0, 0), block_shape=(1, W, 2), order=(2, 1, 0),
        ))
        tl.store(tl.make_block_ptr(
            base=s_base, shape=(1, W, 3), strides=(W * 3, 3, 1),
            offsets=(0, 0, 0), block_shape=(1, W, 2), order=(2, 1, 0),
        ), state12)
        tl.store(tl.make_block_ptr(
            base=s_base + 2, shape=(1, W, 3), strides=(W * 3, 3, 1),
            offsets=(0, 0, 0), block_shape=(1, W, 1), order=(2, 1, 0),
        ), x_raw)
    return acc


@triton.jit
def _lane_row(base, W: tl.constexpr):
    return tl.load(tl.make_block_ptr(
        base=base, shape=(1, 1, W), strides=(W, W, 1),
        offsets=(0, 0, 0), block_shape=(1, 1, W), order=(2, 1, 0),
    ))


@triton.jit
def _gdn_conv_col_tlayout(
    x_ptr, w_ptr, s_ptr,
    n, slot, ch,
    C3,
    SILU: tl.constexpr,
    W: tl.constexpr,
    FRESH_STORE: tl.constexpr = 0,
    SILU_MODE: tl.constexpr = 0,
):
    """K=4 conv column on TAP-MAJOR buffers (experiment, ZEUS_GDN_CONV_TLAYOUT).

    ``conv_state`` is ``[N_pool, 3, C]`` and ``conv_weight`` ``[4, C]``, so every
    tap of W channels is one contiguous row: every load and the state update
    are single-row transfers instead of W-row strided ones (VCS v12: ~114 ns
    per row, ~230 us per core per token for the [C, 3] layout).  Same tap
    order and SiLU as ``_kda_conv_col``; returns ``[1, 1, W]`` fp32.
    """
    x_raw = _lane_row(x_ptr + (n * C3 + ch), W)
    s_base = s_ptr + slot * 3 * C3 + ch
    s0 = _lane_row(s_base, W)
    s1 = _lane_row(s_base + C3, W)
    s2 = _lane_row(s_base + 2 * C3, W)
    w0 = _lane_row(w_ptr + ch, W).to(tl.float32)
    w1 = _lane_row(w_ptr + C3 + ch, W).to(tl.float32)
    w2 = _lane_row(w_ptr + 2 * C3 + ch, W).to(tl.float32)
    w3 = _lane_row(w_ptr + 3 * C3 + ch, W).to(tl.float32)

    acc = tl.zeros((1, 1, W), dtype=tl.float32)
    if SILU_MODE == 15:
        # Current CUDA causal_conv1d_update multiplies BF16 operands before
        # adding to its FP32 accumulator. Fusion must retain those four BF16
        # product boundaries, not replace them by FP32 products.
        acc += (s0.to(tl.float32) * w0).to(tl.bfloat16).to(tl.float32)
        acc += (s1.to(tl.float32) * w1).to(tl.bfloat16).to(tl.float32)
        acc += (s2.to(tl.float32) * w2).to(tl.bfloat16).to(tl.float32)
        acc += (x_raw.to(tl.float32) * w3).to(tl.bfloat16).to(tl.float32)
    else:
        acc = acc + s0.to(tl.float32) * w0
        acc = acc + s1.to(tl.float32) * w1
        acc = acc + s2.to(tl.float32) * w2
        acc = acc + x_raw.to(tl.float32) * w3
    if SILU:
        # SILU_MODE 0: x / (1 + exp(-x)) -- VCS: the tensor divide lowers to a
        # recipe with a 10.8 us VP relayout per 128 channels.  1: x * (1 / (1 +
        # exp(-x))); 2: x * sigmoid(x).  1/2 change rounding at the ulp level.
        if SILU_MODE == 15:
            acc = acc * tl.zeus.sigmoid(acc, approx="accurate", seg_num=64)
        elif SILU_MODE == 1:
            acc = acc * (1.0 / (1.0 + tl.exp(-acc)))
        elif SILU_MODE == 2:
            acc = acc * tl.sigmoid(acc)
        elif SILU_MODE == 4 or SILU_MODE == 5:
            # Divide-free: 1 / y from rsqrt(y)^2, refined by Newton steps
            # r <- r * (2 - y * r).  VCS: the tensor divide costs ~200 us per
            # launch (a per-column VP relayout); exp alone costs ~14 us.
            y = 1.0 + tl.exp(-acc)
            r = tl.rsqrt(y)
            r = r * r
            r = r * (2.0 - y * r)
            if SILU_MODE == 5:
                r = r * (2.0 - y * r)
            acc = acc * r
        elif SILU_MODE == 6:
            # The compiler's divide recipe is ((a*t)*r)*r with r = rsqrt(b*t)
            # issued as a tree-mode VP (the 10.8 us relayout); t is a PWLF
            # prescale.  Same arithmetic with a plain rsqrt, assuming t == 1.
            r = tl.rsqrt(1.0 + tl.exp(-acc))
            acc = (acc * r) * r
        elif SILU_MODE == 7:
            r = tl.rsqrt(1.0 + tl.exp(-acc))
            acc = acc * (r * r)
        elif SILU_MODE == 8:
            # 1 / y as exp(-log(y)).  exp and log are LUT ops whose cost is flat
            # in tile width, while rsqrt/divide costs ~35 cycles per element
            # (probe at W=2048: 2669 vs 72357 cycles).  LUT accuracy, so this
            # needs its own 32-token check.
            acc = acc * tl.exp(-tl.log(1.0 + tl.exp(-acc)))
        elif SILU_MODE == 9:
            # sigmoid(x) = exp(-softplus(-x)); both are LUT ops.
            acc = acc * tl.exp(-tl.zeus.softplus(-acc))
        elif SILU_MODE == 13 or SILU_MODE == 14:
            y13 = 1.0 + tl.exp(-acc)
            r13 = tl.exp(-tl.log(y13))
            r13 = r13 * (2.0 - y13 * r13)
            if SILU_MODE == 14:
                r13 = r13 * (2.0 - y13 * r13)
            acc = acc * r13
        elif SILU_MODE == 10:      # DIAGNOSTIC ONLY (wrong math): no activation
            acc = acc
        elif SILU_MODE == 11:      # DIAGNOSTIC ONLY: exp, no divide
            acc = acc * tl.exp(-acc)
        elif SILU_MODE == 12:      # DIAGNOSTIC ONLY: divide, no exp
            acc = acc / (1.0 + acc * acc)
        else:
            acc = acc / (1.0 + tl.exp(-acc))

    if FRESH_STORE:
        # Store freshly loaded copies so the store sources are never tiles the
        # conv math also consumed (suspected cause of a per-column VP relayout).
        s1 = _lane_row(s_base + C3, W)
        s2 = _lane_row(s_base + 2 * C3, W)
        x_raw = _lane_row(x_ptr + (n * C3 + ch), W)
    row = tl.make_block_ptr(
        base=s_base, shape=(1, 1, W), strides=(W, W, 1),
        offsets=(0, 0, 0), block_shape=(1, 1, W), order=(2, 1, 0),
    )
    tl.store(row, s1)
    tl.store(tl.make_block_ptr(
        base=s_base + C3, shape=(1, 1, W), strides=(W, W, 1),
        offsets=(0, 0, 0), block_shape=(1, 1, W), order=(2, 1, 0),
    ), s2)
    tl.store(tl.make_block_ptr(
        base=s_base + 2 * C3, shape=(1, 1, W), strides=(W, W, 1),
        offsets=(0, 0, 0), block_shape=(1, 1, W), order=(2, 1, 0),
    ), x_raw)
    return acc


@triton.jit
def _gdn_conv_col_select(
    x_ptr, w_ptr, b_ptr, s_ptr,
    n, slot, ch,
    N, N_pool, C3,
    HAS_BIAS: tl.constexpr,
    SILU: tl.constexpr,
    KERNEL_WIDTH: tl.constexpr,
    W: tl.constexpr,
    HW_SIGMOID: tl.constexpr,
    FLAT_STATE: tl.constexpr,
    SILU_MODE: tl.constexpr = 0,
):
    if FLAT_STATE >= 10:
        return _gdn_conv_col_tlayout(
            x_ptr, w_ptr, s_ptr, n, slot, ch, C3, SILU, W, FLAT_STATE == 14, SILU_MODE,
        )
    elif FLAT_STATE >= 6 and not HAS_BIAS:
        return _gdn_conv_col_lane_block(
            x_ptr, w_ptr, b_ptr, s_ptr, n, slot, ch, N, N_pool, C3,
            SILU, W, HW_SIGMOID, FLAT_STATE >= 8,
        )
    elif FLAT_STATE >= 4:
        return _gdn_conv_col_lane8(
            x_ptr, w_ptr, b_ptr, s_ptr, n, slot, ch, N, N_pool, C3,
            HAS_BIAS, SILU, W, HW_SIGMOID,
        )
    elif FLAT_STATE:
        return _gdn_conv_col_flat_state(
            x_ptr, w_ptr, b_ptr, s_ptr, n, slot, ch, N, N_pool, C3,
            HAS_BIAS, SILU, W, HW_SIGMOID, FLAT_STATE >= 2,
        )
    else:
        return _kda_conv_col(
            x_ptr, w_ptr, b_ptr, s_ptr, n, slot, ch, N, N_pool, C3,
            HAS_BIAS, SILU, KERNEL_WIDTH, W, HW_SIGMOID,
        )


@triton.jit
def sgl_fused_conv_recurrent_gdn_indexed_decode_kernel_bf16(
    # conv inputs
    x_ptr,              # *bf16 [N, C]
    conv_weight_ptr,    # *bf16 [C, KERNEL_WIDTH]
    conv_bias_ptr,      # *bf16 [C], only read when HAS_BIAS
    conv_state_ptr,     # *bf16 [N_pool, C, KERNEL_WIDTH-1], in place
    # recurrent inputs
    g_ptr,              # *fp32 [N, Hv]   per-head scalar log-decay
    beta_ptr,           # *fp32 [N, Hv]
    state_ptr,          # *fp32 [N_pool, Hv, Dk, Dv], in place
    cache_indices_ptr,  # *i32  [N]
    o_ptr,              # *bf16 [N, Hv, Dv]
    conv_out_ptr,       # *bf16 [N, C] scratch; only read when FLAT_STATE >= 15
    # runtime scalars
    scale, eps,
    N, N_pool, C, KD, Hk, Hv,
    HAS_BIAS: tl.constexpr,
    SILU: tl.constexpr,
    USE_QK_L2NORM: tl.constexpr,
    KERNEL_WIDTH: tl.constexpr,
    CORE_NUM: tl.constexpr,
    Dk: tl.constexpr,
    Dv: tl.constexpr,
    KV_GROUP: tl.constexpr,
    HW_SIGMOID: tl.constexpr,
    FLAT_STATE: tl.constexpr = 0,
    NUM_VP: tl.constexpr = 1,
    FLAT_S_IO: tl.constexpr = 0,
    HOIST_GB: tl.constexpr = 0,
    INT_ROUND: tl.constexpr = 0,
    SILU_MODE: tl.constexpr = 0,
    HKPC: tl.constexpr = 0,
):
    core_id = tl.program_id(axis=0)

    k_heads_per_core = tl.cdiv(Hk, CORE_NUM)
    hk_begin = core_id * k_heads_per_core
    hk_end = tl.minimum(hk_begin + k_heads_per_core, Hk)

    idx_tmpl = tl.make_block_ptr(
        base=cache_indices_ptr, shape=(1, N), strides=(N, 1),
        offsets=(0, 0), block_shape=(1, 1), order=(1, 0),
    )
    # g and beta share the [N*Hv] per-(token, value-head) scalar layout.
    g_tmpl = tl.make_block_ptr(
        base=g_ptr, shape=(N * Hv, 1, 1), strides=(1, 1, 1),
        offsets=(0, 0, 0), block_shape=(1, 1, 1), order=(2, 1, 0),
    )
    beta_tmpl = tl.make_block_ptr(
        base=beta_ptr, shape=(N * Hv, 1, 1), strides=(1, 1, 1),
        offsets=(0, 0, 0), block_shape=(1, 1, 1), order=(2, 1, 0),
    )
    o_tmpl = tl.make_block_ptr(
        base=o_ptr, shape=(N * Hv, 1, Dv), strides=(Dv, Dv, 1),
        offsets=(0, 0, 0), block_shape=(1, 1, Dv), order=(2, 1, 0),
    )
    state_tmpl = tl.make_block_ptr(
        base=state_ptr, shape=(N_pool * Hv, Dk, Dv), strides=(Dk * Dv, Dv, 1),
        offsets=(0, 0, 0), block_shape=(1, Dk, Dv), order=(2, 1, 0),
    )
    # FLAT_STATE == 12: the state tile is permuted to [Dv, Dk] after the load
    # (and back before the store) so both Dk reductions run over the last axis.  VCS v14:
    # reducing over axis 1 of [1, Dk, Dv] is a cross-lane "Tree-C" reduction
    # (4.0 us) plus a compiler-inserted layout restore on the VP (10.8 us),
    # twice per value head.
    o_col_tmpl = tl.make_block_ptr(
        base=o_ptr, shape=(N * Hv, Dv, 1), strides=(Dv, 1, 1),
        offsets=(0, 0, 0), block_shape=(1, Dv, 1), order=(2, 1, 0),
    )
    # The same [Dk, Dv] slab as a few long contiguous rows (FLAT_S_IO elements
    # each; 0 = off).  VCS charges block transfers per descriptor row: the
    # [1, Dk, Dv] fp32 tile is 128 rows of 512 B and its store took ~14.7 us.
    # Rows stay under the descriptor's 12-bit W limit.
    FLAT_W: tl.constexpr = FLAT_S_IO if FLAT_S_IO > 0 else Dv
    FLAT_ROWS: tl.constexpr = (Dk * Dv) // FLAT_W
    state_flat_tmpl = tl.make_block_ptr(
        base=state_ptr, shape=(N_pool * Hv * FLAT_ROWS, 1, FLAT_W),
        strides=(FLAT_W, FLAT_W, 1),
        offsets=(0, 0, 0), block_shape=(FLAT_ROWS, 1, FLAT_W), order=(2, 1, 0),
    )

    # Token-major order hoists the indexed-slot load and validity checks out of
    # the head loop, preserving increasing-token updates for repeated slots
    # while each core still exclusively owns its key-head range.
    for n in tl.range(0, N):
        slot_tile = tl.load(tl.advance(idx_tmpl, (0, n)))
        slot = tl.reshape(slot_tile, ()).to(tl.int32)

        # Invalid rows are padding/no-op rows.  Guard before constructing any
        # conv/state address so -1 and high-OOB slots cannot alias a real pool
        # entry.  A caller-provided output row is left unchanged.
        if slot >= 0:
            if slot < N_pool:
                if FLAT_STATE >= 15:
                    # Phase 0: this core's q / k / v channels are each one
                    # contiguous range, so the whole conv is 3 wide columns.
                    # Probe: 4096 channels cost 29,894 cycles as 16 columns of
                    # 128 but 10,367 as 4 of 1024.
                    WQK: tl.constexpr = HKPC * Dk
                    WV: tl.constexpr = HKPC * KV_GROUP * Dv
                    for part in tl.static_range(2):
                        base_qk = (hk_begin * Dk) if part == 0 else (KD + hk_begin * Dk)
                        wide = _gdn_conv_col_tlayout(
                            x_ptr, conv_weight_ptr, conv_state_ptr,
                            n, slot, base_qk, C, SILU, WQK, FLAT_STATE >= 14, SILU_MODE)
                        tl.store(tl.make_block_ptr(
                            base=conv_out_ptr + n * C + base_qk, shape=(1, 1, WQK),
                            strides=(WQK, WQK, 1), offsets=(0, 0, 0),
                            block_shape=(1, 1, WQK), order=(2, 1, 0)), wide.to(tl.bfloat16))
                    v_base = 2 * KD + hk_begin * KV_GROUP * Dv
                    wide_v = _gdn_conv_col_tlayout(
                        x_ptr, conv_weight_ptr, conv_state_ptr,
                        n, slot, v_base, C, SILU, WV, FLAT_STATE >= 14, SILU_MODE)
                    tl.store(tl.make_block_ptr(
                        base=conv_out_ptr + n * C + v_base, shape=(1, 1, WV),
                        strides=(WV, WV, 1), offsets=(0, 0, 0),
                        block_shape=(1, 1, WV), order=(2, 1, 0)), wide_v.to(tl.bfloat16))

                for hk in tl.range(hk_begin, hk_end):
                    q_ch = hk * Dk
                    k_ch = KD + hk * Dk
                    if HOIST_GB:
                        # KV_GROUP == 2: issue both value heads' g / beta
                        # loads before the q/k conv.  VCS timed each of these
                        # 4-byte loads at ~4.5 us when issued right before the
                        # recurrent update that waits on them.
                        row0 = n * Hv + hk * KV_GROUP
                        g_pre0 = tl.load(tl.advance(g_tmpl, (row0, 0, 0)),
                                         boundary_check=(0, 1, 2), padding_option="zero").to(tl.float32)
                        g_pre1 = tl.load(tl.advance(g_tmpl, (row0 + 1, 0, 0)),
                                         boundary_check=(0, 1, 2), padding_option="zero").to(tl.float32)
                        b_pre0 = tl.load(tl.advance(beta_tmpl, (row0, 0, 0)),
                                         boundary_check=(0, 1, 2), padding_option="zero")
                        b_pre1 = tl.load(tl.advance(beta_tmpl, (row0 + 1, 0, 0)),
                                         boundary_check=(0, 1, 2), padding_option="zero")
                        decay_pre0 = tl.exp(g_pre0)
                        decay_pre1 = tl.exp(g_pre1)

                    # ── Phase A: conv q / k ONCE per key head (the conv state
                    #    advance is a RMW — it must not run per value head) ──
                    if FLAT_STATE >= 15:
                        # already conv'd and bf16-rounded in phase 0
                        q_c = _lane_row(conv_out_ptr + n * C + q_ch, Dk).to(tl.float32)
                    else:
                        q_c = _gdn_conv_col_select(
                            x_ptr, conv_weight_ptr, conv_bias_ptr, conv_state_ptr,
                            n, slot, q_ch, N, N_pool, C,
                            HAS_BIAS, SILU, KERNEL_WIDTH, Dk, HW_SIGMOID, FLAT_STATE, SILU_MODE,
                        )
                        if INT_ROUND:
                            q_c = _round_bf16_f32(q_c)
                        else:
                            q_c = q_c.to(tl.bfloat16).to(tl.float32)
                    if FLAT_STATE >= 15:
                        # already conv'd and bf16-rounded in phase 0
                        k_c = _lane_row(conv_out_ptr + n * C + k_ch, Dk).to(tl.float32)
                    else:
                        k_c = _gdn_conv_col_select(
                            x_ptr, conv_weight_ptr, conv_bias_ptr, conv_state_ptr,
                            n, slot, k_ch, N, N_pool, C,
                            HAS_BIAS, SILU, KERNEL_WIDTH, Dk, HW_SIGMOID, FLAT_STATE, SILU_MODE,
                        )
                        if INT_ROUND:
                            k_c = _round_bf16_f32(k_c)
                        else:
                            k_c = k_c.to(tl.bfloat16).to(tl.float32)
                    # FLAT_STATE >= 2 hands back lane-dense [1, 1, Dk] rows.
                    # Mode 2 turns them back into [1, Dk, 1] columns first;
                    # mode 3 also runs the L2 norm and scale on the rows and
                    # transposes only the finished q_eff / k_normed.
                    NORM_AXIS: tl.constexpr = 2 if (FLAT_STATE == 3 or FLAT_STATE == 5 or FLAT_STATE == 7 or FLAT_STATE == 9 or FLAT_STATE >= 11) else 1
                    if FLAT_STATE == 2 or FLAT_STATE == 4 or FLAT_STATE == 6 or FLAT_STATE == 8 or FLAT_STATE == 10:
                        q_c = tl.reshape(q_c, (1, Dk, 1))
                        k_c = tl.reshape(k_c, (1, Dk, 1))

                    if USE_QK_L2NORM:
                        q_rrms = tl.rsqrt(
                            tl.sum(q_c * q_c, axis=NORM_AXIS, keep_dims=True) + eps
                        )
                        q_normed = q_c * q_rrms
                        k_rrms = tl.rsqrt(
                            tl.sum(k_c * k_c, axis=NORM_AXIS, keep_dims=True) + eps
                        )
                        k_normed = k_c * k_rrms
                    else:
                        q_normed = q_c
                        k_normed = k_c

                    q_eff = q_normed * scale
                    if FLAT_STATE == 3 or FLAT_STATE == 5 or FLAT_STATE == 7 or FLAT_STATE == 9 or FLAT_STATE == 11:
                        q_eff = tl.reshape(q_eff, (1, Dk, 1))
                        k_normed = tl.reshape(k_normed, (1, Dk, 1))

                    # ── Phase B: the kv_group value heads sharing this q/k ──
                    # Keep this a real loop, not tl.static_range: unrolling
                    # duplicates the [1, Dk, Dv] fp32 state working set (64 KiB
                    # at Dk=Dv=128) per iteration and blows the 512 KiB L2
                    # budget (AddressAllocation: SRAM usage exceeds capacity).
                    for j in tl.range(0, KV_GROUP):
                        hv = hk * KV_GROUP + j
                        v_ch = 2 * KD + hv * Dv
                        row = n * Hv + hv

                        if FLAT_STATE >= 15:
                            v_col = _lane_row(conv_out_ptr + n * C + v_ch, Dv).to(tl.float32)
                            v_tile = tl.reshape(v_col, (1, Dv, 1))
                        else:
                            v_col = _gdn_conv_col_select(
                                x_ptr, conv_weight_ptr, conv_bias_ptr, conv_state_ptr,
                                n, slot, v_ch, N, N_pool, C,
                                HAS_BIAS, SILU, KERNEL_WIDTH, Dv, HW_SIGMOID, FLAT_STATE, SILU_MODE,
                            )
                            if FLAT_STATE >= 12:
                                if INT_ROUND:
                                    v_tile = tl.reshape(_round_bf16_f32(v_col), (1, Dv, 1))
                                else:
                                    v_tile = tl.reshape(v_col.to(tl.bfloat16), (1, Dv, 1)).to(tl.float32)
                            elif INT_ROUND:
                                v_tile = tl.reshape(_round_bf16_f32(v_col), (1, 1, Dv))
                            else:
                                v_tile = tl.reshape(v_col.to(tl.bfloat16), (1, 1, Dv)).to(tl.float32)

                        if HOIST_GB:
                            decay = tl.where(j == 0, decay_pre0, decay_pre1)
                            beta_tile = tl.where(j == 0, b_pre0, b_pre1)
                        else:
                            g_tile = tl.load(
                                tl.advance(g_tmpl, (row, 0, 0)),
                                boundary_check=(0, 1, 2), padding_option="zero",
                            ).to(tl.float32)
                            beta_tile = tl.load(
                                tl.advance(beta_tmpl, (row, 0, 0)),
                                boundary_check=(0, 1, 2), padding_option="zero",
                            )
                            # Scalar decay: broadcasts over BOTH the Dk and Dv
                            # axes of the state tile (KDA: over Dv only).
                            decay = tl.exp(g_tile)
                        state_pair = slot * Hv + hv

                        if FLAT_STATE >= 12:
                            if FLAT_STATE >= 13:
                                # state_pool stored transposed, [.., Dv, Dk]: the
                                # load already is the [Dv, Dk] tile (Dk == Dv).
                                St = tl.load(tl.advance(state_tmpl, (state_pair, 0, 0))).to(tl.float32)
                            else:
                                St = tl.permute(
                                    tl.load(tl.advance(state_tmpl, (state_pair, 0, 0))).to(tl.float32),
                                    (0, 2, 1),
                                )
                            St = St * decay
                            v_hat_c = tl.sum(St * k_normed, axis=2, keep_dims=True)     # [1, Dv, 1]
                            delta_c = beta_tile * (v_tile - v_hat_c)
                            St = St + delta_c * k_normed
                            o_c = tl.sum(St * q_eff, axis=2, keep_dims=True)            # [1, Dv, 1]
                            # One contiguous row store: a [1, Dv, 1] column store is Dv
                            # 2-byte DMA rows (VCS v16: 18.6 us, and the state store
                            # queued behind it).
                            tl.store(tl.advance(o_tmpl, (row, 0, 0)),
                                     tl.reshape(o_c, (1, 1, Dv)).to(tl.bfloat16),
                                     boundary_check=(0, 1, 2))
                            if FLAT_STATE >= 13:
                                tl.store(tl.advance(state_tmpl, (state_pair, 0, 0)), St)
                            else:
                                tl.store(tl.advance(state_tmpl, (state_pair, 0, 0)), tl.permute(St, (0, 2, 1)))
                        elif FLAT_S_IO:
                            S = tl.reshape(
                                tl.load(tl.advance(state_flat_tmpl, (state_pair * FLAT_ROWS, 0, 0))),
                                (1, Dk, Dv),
                            ).to(tl.float32)
                        else:
                            S = tl.load(
                                tl.advance(state_tmpl, (state_pair, 0, 0)),
                                boundary_check=(0, 1, 2), padding_option="zero",
                            ).to(tl.float32)

                        if FLAT_STATE < 12:
                            S = _vp(S * decay, NUM_VP)
                            v_hat = tl.sum(_vp(S * k_normed, NUM_VP), axis=1, keep_dims=True)
                            delta = beta_tile * (v_tile - v_hat)
                            # The rank-1 update has no legal exact VP split
                            # ("exact local vp_policy=2 cannot be satisfied"), so
                            # it stays on one VP; the other full-tile ops split.
                            S = S + k_normed * delta
                            o_tile = tl.sum(_vp(S * q_eff, NUM_VP), axis=1, keep_dims=True)

                            tl.store(
                                tl.advance(o_tmpl, (row, 0, 0)),
                                o_tile.to(tl.bfloat16),
                                boundary_check=(0, 1, 2),
                            )
                            if FLAT_S_IO:
                                tl.store(
                                    tl.advance(state_flat_tmpl, (state_pair * FLAT_ROWS, 0, 0)),
                                    tl.reshape(S, (FLAT_ROWS, 1, FLAT_W)),
                                )
                            else:
                                tl.store(
                                    tl.advance(state_tmpl, (state_pair, 0, 0)),
                                    S,
                                    boundary_check=(0, 1, 2),
                                )


@triton.jit
def _gdn_update_loaded_state_dv_tile(
    S, v_tile, q_eff, k_normed, decay, beta_tile,
    Dk: tl.constexpr,
    DV_BLOCK: tl.constexpr,
    OPTIMIZE_TILES: tl.constexpr = False,
    TUNED_STATE: tl.constexpr = False,
):
    """Reduce over contiguous K locally, preserving the external FP32 layout.

    Calibrated profiles use the transpose; other profiles stay native.
    Only the on-chip tile is transposed; persistent state keeps [Dk, Dv].
    """
    if OPTIMIZE_TILES and TUNED_STATE:
        St = tl.reshape(tl.permute(S, (0, 2, 1)), (DV_BLOCK, Dk))
        kt = tl.reshape(k_normed, (1, Dk))
        qt = tl.reshape(q_eff, (1, Dk))
        vt = tl.reshape(v_tile, (DV_BLOCK, 1))
        St = ztl.vp_hint(St * tl.reshape(decay, (1, 1)), num_vp=4)
        v_hat = ztl.vp_hint(tl.sum(ztl.vp_hint(St * kt, num_vp=4), axis=1, keep_dims=True), num_vp=4)
        delta = ztl.vp_hint(tl.reshape(beta_tile, (1, 1)) * (vt - v_hat), num_vp=1)
        St = ztl.vp_hint(St + ztl.vp_hint(delta * kt, num_vp=4), num_vp=4)
        output = ztl.vp_hint(tl.sum(ztl.vp_hint(St * qt, num_vp=4), axis=1, keep_dims=True), num_vp=4)
        return tl.permute(tl.reshape(St, (1, DV_BLOCK, Dk)), (0, 2, 1)), tl.reshape(output, (1, 1, DV_BLOCK))
    elif OPTIMIZE_TILES:
        St = tl.permute(S, (0, 2, 1))
        kt = tl.reshape(k_normed, (1, 1, Dk))
        qt = tl.reshape(q_eff, (1, 1, Dk))
        vt = tl.reshape(v_tile, (1, DV_BLOCK, 1))
        St = St * decay
        v_hat = tl.sum(St * kt, axis=2, keep_dims=True)
        delta = beta_tile * (vt - v_hat)
        St = St + delta * kt
        o_tile = tl.reshape(tl.sum(St * qt, axis=2, keep_dims=True), (1, 1, DV_BLOCK))
        return tl.permute(St, (0, 2, 1)), o_tile
    else:
        S = S * decay
        v_hat = tl.sum(S * k_normed, axis=1, keep_dims=True)
        delta = beta_tile * (v_tile - v_hat)
        S = S + k_normed * delta
        o_tile = tl.sum(S * q_eff, axis=1, keep_dims=True)
        return S, o_tile


@triton.jit
def _gdn_finish_value_head_dvblocked_k4(
    x_ptr, conv_weight_ptr, conv_bias_ptr, conv_state_ptr,
    g_ptr, beta_ptr, state_ptr, o_ptr,
    q_eff, k_normed,
    n, slot, hk, j,
    N, N_pool, C, KD, Hv,
    Dk: tl.constexpr,
    Dv: tl.constexpr,
    KV_GROUP: tl.constexpr,
    DV_BLOCK: tl.constexpr,
    TAP_MAJOR: tl.constexpr = False,
    OPTIMIZE_TILES: tl.constexpr = False,
    TUNED_STATE: tl.constexpr = False,
):
    """Process one value head using FP32 recurrent-state DV tiles."""
    tl.static_assert(Dv % DV_BLOCK == 0)
    hv = hk * KV_GROUP + j
    row = n * Hv + hv
    state_pair = slot * Hv + hv

    g_tile = tl.load(
        tl.make_block_ptr(
            base=g_ptr, shape=(N * Hv, 1, 1), strides=(1, 1, 1),
            offsets=(row, 0, 0), block_shape=(1, 1, 1), order=(2, 1, 0),
        ),
        boundary_check=(0, 1, 2), padding_option="zero",
    ).to(tl.float32)
    beta_tile = tl.load(
        tl.make_block_ptr(
            base=beta_ptr, shape=(N * Hv, 1, 1), strides=(1, 1, 1),
            offsets=(row, 0, 0), block_shape=(1, 1, 1), order=(2, 1, 0),
        ),
        boundary_check=(0, 1, 2), padding_option="zero",
    ).to(tl.float32)
    decay = tl.exp(g_tile)

    for dv_off in tl.range(0, Dv, step=DV_BLOCK):
        v_ch = 2 * KD + hv * Dv + dv_off
        v_col = _gdn_conv_col_k4_block(
            x_ptr, conv_weight_ptr, conv_bias_ptr, conv_state_ptr,
            n, slot, v_ch, N, N_pool, C,
            False, True, DV_BLOCK, False, TAP_MAJOR, OPTIMIZE_TILES, TUNED_STATE,
        ).to(tl.bfloat16)
        v_tile = tl.reshape(v_col, (1, 1, DV_BLOCK)).to(tl.float32)

        if OPTIMIZE_TILES:
            state_base = state_ptr + state_pair * Dk * Dv + dv_off
            # Keep logical Dv so DV64 retains the physical state row pitch.
            state_shape = (1, Dk, Dv)
            state_pos = (0, 0, 0)
            output_base = o_ptr + row * Dv + dv_off
            output_shape = (1, 1, DV_BLOCK)
            output_pos = (0, 0, 0)
        else:
            state_base = state_ptr
            state_shape = (N_pool * Hv, Dk, Dv)
            state_pos = (state_pair, 0, dv_off)
            output_base = o_ptr
            output_shape = (N * Hv, 1, Dv)
            output_pos = (row, 0, dv_off)
        state_block = tl.make_block_ptr(
            base=state_base, shape=state_shape,
            strides=(Dk * Dv, Dv, 1),
            offsets=state_pos,
            block_shape=(1, Dk, DV_BLOCK), order=(2, 1, 0),
        )
        S = tl.load(
            state_block, boundary_check=(0, 1, 2), padding_option="zero",
        ).to(tl.float32)
        S, o_tile = _gdn_update_loaded_state_dv_tile(
            S, v_tile, q_eff, k_normed, decay, beta_tile, Dk, DV_BLOCK, OPTIMIZE_TILES, TUNED_STATE,
        )
        tl.store(
            tl.make_block_ptr(
                base=output_base, shape=output_shape, strides=(Dv, Dv, 1),
                offsets=output_pos, block_shape=(1, 1, DV_BLOCK),
                order=(2, 1, 0),
            ),
            o_tile.to(tl.bfloat16), boundary_check=(0, 1, 2),
        )
        tl.store(state_block, S, boundary_check=(0, 1, 2))


@triton.jit
def sgl_fused_conv_recurrent_gdn_indexed_dvblocked_kernel_bf16(
    x_ptr, conv_weight_ptr, conv_bias_ptr, conv_state_ptr,
    g_ptr, beta_ptr, state_ptr, cache_indices_ptr, o_ptr,
    scale, eps,
    N, N_pool, C, KD, Hk, Hv,
    CORE_NUM: tl.constexpr,
    Dk: tl.constexpr,
    Dv: tl.constexpr,
    KV_GROUP: tl.constexpr,
    DV_BLOCK: tl.constexpr,
    TAP_MAJOR: tl.constexpr = False,
    OPTIMIZE_TILES: tl.constexpr = False,
    TUNED_STATE: tl.constexpr = False,
):
    """K=4 decode with profile-specific DV64 or full-Dv tiles."""
    tl.static_assert(Dk == 128)
    tl.static_assert(Dv == 128)
    # KV_GROUP 只需要是正数：它在这里只经由 ``hv = hk * KV_GROUP + j`` 和
    # ``for j in tl.range(0, KV_GROUP)`` 出现，两处都是通用写法。此前写死成 2
    # 是因为当时只有 Qwen3.5-9B/4B 这一组形状（Hv=32, Hk=16）。Qwen3.5-0.8B 的
    # Hv == Hk == 16 给出 KV_GROUP == 1，走的仍然是同一段代码。
    tl.static_assert(KV_GROUP >= 1)
    if TUNED_STATE:
        ztl.parallel_executor_hint()
    tl.static_assert(DV_BLOCK == 64 or DV_BLOCK == 128)

    core_id = tl.program_id(axis=0)
    k_heads_per_core = tl.cdiv(Hk, CORE_NUM)
    hk_begin = core_id * k_heads_per_core
    hk_end = tl.minimum(hk_begin + k_heads_per_core, Hk)

    idx_tmpl = tl.make_block_ptr(
        base=cache_indices_ptr, shape=(1, N), strides=(N, 1),
        offsets=(0, 0), block_shape=(1, 1), order=(1, 0),
    )
    for n in tl.range(0, N):
        slot_tile = tl.load(tl.advance(idx_tmpl, (0, n)))
        slot = tl.reshape(slot_tile, ()).to(tl.int32)
        if slot >= 0:
            if slot < N_pool:
                for hk in tl.range(hk_begin, hk_end):
                    q_ch = hk * Dk
                    k_ch = KD + hk * Dk
                    q_c = _gdn_conv_col_k4_block(
                        x_ptr, conv_weight_ptr, conv_bias_ptr, conv_state_ptr,
                        n, slot, q_ch, N, N_pool, C,
                        False, True, Dk, False, TAP_MAJOR, OPTIMIZE_TILES, TUNED_STATE,
                    ).to(tl.bfloat16).to(tl.float32)
                    k_c = _gdn_conv_col_k4_block(
                        x_ptr, conv_weight_ptr, conv_bias_ptr, conv_state_ptr,
                        n, slot, k_ch, N, N_pool, C,
                        False, True, Dk, False, TAP_MAJOR, OPTIMIZE_TILES, TUNED_STATE,
                    ).to(tl.bfloat16).to(tl.float32)

                    if OPTIMIZE_TILES and TUNED_STATE:
                        q_c = tl.reshape(q_c, (1, 1, Dk))
                        k_c = tl.reshape(k_c, (1, 1, Dk))
                        q_rrms = tl.rsqrt(tl.sum(q_c * q_c, axis=2, keep_dims=True) + eps)
                        k_rrms = tl.rsqrt(tl.sum(k_c * k_c, axis=2, keep_dims=True) + eps)
                        q_eff = tl.reshape((q_c * q_rrms) * scale, (1, Dk, 1))
                        k_normed = tl.reshape(k_c * k_rrms, (1, Dk, 1))
                    else:
                        q_rrms = tl.rsqrt(
                            tl.sum(q_c * q_c, axis=1, keep_dims=True) + eps
                        )
                        q_normed = q_c * q_rrms
                        k_rrms = tl.rsqrt(
                            tl.sum(k_c * k_c, axis=1, keep_dims=True) + eps
                        )
                        k_normed = k_c * k_rrms
                        q_eff = q_normed * scale

                    # Keep the value-head loop dynamic. Static expansion exceeds
                    # the tested SRAM/BReg resource envelope for this shape.
                    for j in tl.range(0, KV_GROUP):
                        _gdn_finish_value_head_dvblocked_k4(
                            x_ptr, conv_weight_ptr, conv_bias_ptr,
                            conv_state_ptr, g_ptr, beta_ptr, state_ptr,
                            o_ptr, q_eff, k_normed, n, slot, hk, j,
                            N, N_pool, C, KD, Hv,
                            Dk, Dv, KV_GROUP, DV_BLOCK, TAP_MAJOR, OPTIMIZE_TILES, TUNED_STATE,
                        )


def fused_conv_recurrent_gdn_indexed(
    x,
    conv_weight,
    conv_bias,
    conv_state,
    g,
    beta,
    state_pool,
    cache_indices,
    activation: Optional[str] = "silu",
    scale: Optional[float] = None,
    eps: float = 1e-6,
    use_qk_l2norm: bool = True,
    o: Optional[object] = None,
    *,
    conv_state_layout: str = "channel_major",
    hw_sigmoid: bool = False,
    enable_jit: bool = True,
):
    """Fused decode-step conv + Gated-DeltaNet recurrent (GDN chain step 2).

    Consumes the checkpoint-layout ``x`` ``[N, C]`` from ``linear_bf16_gdn_in``
    (``C = 2*key_dim + value_dim``), applies the per-channel causal conv
    (updating ``conv_state`` in place), and feeds the conv q/k/v straight into
    the recurrent state update on ``state_pool`` (in place at ``cache_indices``).
    Returns ``o`` ``[N, Hv, Dv]`` bf16.

    ``g`` and ``beta`` are ``[N, Hv]`` fp32 per-(token, value-head) scalars.
    ``key_dim`` / ``num_k_heads`` / ``kv_group`` are derived from ``C`` and the
    state pool shape — no extra arguments.

    Strict decode only: ``T == N``, token n -> pool slot ``cache_indices[n]``.
    Slots outside ``[0, N_pool)`` are no-ops; a supplied ``o[n]`` is preserved.
    Repeated valid slots are updated in increasing token order. Compatible
    K=4/D128 shapes use DV64. Two-core B1/Hk=Hv=16 and calibrated
    B1/B2/B4 Hk=16/Hv=32 profiles use full-Dv tiles.
    Other shapes retain the generic kernel.

    ``conv_state_layout="tap_major"`` explicitly accepts persistent BF16
    ``[pool, 3, 6144]`` history for two-core K4/D128 Hk=Hv=16 only, with no bias,
    SiLU and QK L2norm. Convert once with ``gdn_conv_state_convert_layout``;
    decode performs no layout conversion. All pool producers, slot copies and
    snapshots must preserve the selected layout. Recurrent state is unchanged.

    """
    from torch_zeus.zeus.indexing import as_kernel_index

    assert x.ndim == 2 and x.dtype == torch.bfloat16 and x.is_contiguous(), \
        "x must be bf16 [N, C] contiguous"
    N = int(x.shape[0])
    C = int(x.shape[1])

    assert state_pool.ndim == 4 and state_pool.dtype == torch.float32 \
        and state_pool.is_contiguous()
    N_pool, Hv, Dk, Dv = (int(v) for v in state_pool.shape)
    assert 0 < Dk <= MAX_HEAD_DIM and 0 < Dv <= MAX_HEAD_DIM, (Dk, Dv, MAX_HEAD_DIM)
    assert Dk == Dv, f"Dk={Dk} must equal Dv={Dv} for the fused qkv layout"

    VD = Hv * Dv
    two_kd = C - VD
    assert two_kd > 0 and two_kd % 2 == 0, (
        f"x.shape[1]={C} must be 2*key_dim + value_dim with value_dim={VD}"
    )
    KD = two_kd // 2
    assert KD % Dk == 0, f"key_dim={KD} must be a multiple of Dk={Dk}"
    Hk = KD // Dk
    assert Hk > 0 and Hv % Hk == 0, (
        f"num_v_heads={Hv} must be a multiple of num_k_heads={Hk}"
    )
    kv_group = Hv // Hk
    assert N == 0 or N_pool > 0, "N_pool must be positive when N > 0"

    assert conv_weight.ndim == 2 and int(conv_weight.shape[0]) == C \
        and conv_weight.dtype == torch.bfloat16 and conv_weight.is_contiguous()
    kernel_width = int(conv_weight.shape[1])
    if not 2 <= kernel_width <= 5:
        raise ValueError(
            "fused_conv_recurrent_gdn_indexed: "
            f"kernel_width must be in [2, 5], got {kernel_width}"
        )

    assert conv_state.ndim == 3 and conv_state.is_contiguous() \
        and conv_state.dtype == torch.bfloat16
    if conv_state_layout not in ("channel_major", "tap_major"):
        raise ValueError("conv_state_layout must be channel_major or tap_major")
    tap_major = conv_state_layout == "tap_major"
    expected_conv_shape = (
        (N_pool, kernel_width - 1, C) if tap_major
        else (N_pool, C, kernel_width - 1)
    )
    assert tuple(conv_state.shape) == expected_conv_shape, (
        f"conv_state.shape {tuple(conv_state.shape)} != "
        f"{expected_conv_shape}"
    )

    if tap_major and conv_state.storage_offset():
        raise ValueError("tap_major history requires zero storage_offset")

    has_bias = conv_bias is not None
    if has_bias:
        assert tuple(conv_bias.shape) == (C,) and conv_bias.dtype == torch.bfloat16 \
            and conv_bias.is_contiguous()
        bias_arg = conv_bias
    else:
        bias_arg = x  # never read when HAS_BIAS=0; pass a valid pointer

    assert g.ndim == 2 and tuple(g.shape) == (N, Hv) and g.dtype == torch.float32 \
        and g.is_contiguous(), \
        f"g must be contiguous fp32 [N, Hv] = {(N, Hv)}, got {tuple(g.shape)}"
    assert beta.ndim == 2 and tuple(beta.shape) == (N, Hv) \
        and beta.dtype == torch.float32 and beta.is_contiguous()
    if cache_indices.device != x.device:
        raise ValueError("cache_indices must share the input device")
    cache_indices = as_kernel_index(
        cache_indices, op_name="sgl_fused_conv_recurrent_gdn_indexed", arg_name="cache_indices"
    )
    assert cache_indices.ndim == 1 and int(cache_indices.shape[0]) == N \
        and cache_indices.dtype == torch.int32 and cache_indices.is_contiguous()

    if tap_major and not (
        CORE_NUM == 2 and C == 6144 and Hk == Hv == 16 and Dk == Dv == 128
        and kernel_width == 4 and not has_bias
        and activation in ("silu", "swish") and use_qk_l2norm and not hw_sigmoid
    ):
        raise ValueError(
            "tap_major requires two-core Qwen0.8B K4/D128, no bias, SiLU and QK L2norm"
        )
    for name, tensor in (
        ("conv_weight", conv_weight), ("conv_state", conv_state), ("g", g),
        ("beta", beta), ("state_pool", state_pool), ("conv_bias", conv_bias), ("o", o),
    ):
        if tensor is not None and tensor.device != x.device:
            raise ValueError(f"{name} must share the input device")

    if scale is None:
        scale = float(Dk) ** -0.5

    if o is None:
        o = torch.empty((N, Hv, Dv), dtype=torch.bfloat16, device=x.device)
    else:
        assert (
            tuple(o.shape) == (N, Hv, Dv)
            and o.dtype == torch.bfloat16
            and o.is_contiguous()
        )

    if N == 0:
        return o

    silu = activation in ("silu", "swish")
    use_dvblocked = (
        C == 2 * KD + Hv * Dv
        and KD == Hk * Dk
        and Hv == Hk * kv_group
        and Hk % CORE_NUM == 0
        and Dk == Q007_HEAD_DIM
        and Dv == Q007_HEAD_DIM
        # DV64 快路对 kv_group 只要求是正数，见 kernel 顶部的 static_assert。
        # 9b/4b 是 2，0.8b 是 1。
        and kv_group >= 1
        and kernel_width == Q007_KERNEL_WIDTH
        and not has_bias
        and silu
        and use_qk_l2norm
        and not hw_sigmoid
    )
    if use_dvblocked:
        # Full-Dv local tiles are calibrated for the 9B head geometry at
        # these decode batches. Keep other profiles on their existing paths.
        full_dv_profile = (
            CORE_NUM == 2 and Hk == 16 and Hv == 32
            and N in (1, 2, 4) and not tap_major
        )
        dv_block = Dv if full_dv_profile else (
            QWEN08B_DV_BLOCK
            if N == 1 and CORE_NUM == 2 and Hk == 16 and kv_group == 1
            else Q007_DV_BLOCK
        )
        sgl_fused_conv_recurrent_gdn_indexed_dvblocked_kernel_bf16[(CORE_NUM,)](
            x, conv_weight, bias_arg, conv_state,
            g, beta, state_pool, cache_indices, o,
            float(scale), float(eps),
            N, N_pool, C, KD, Hk, Hv,
            CORE_NUM=CORE_NUM,
            Dk=Dk,
            Dv=Dv,
            KV_GROUP=kv_group,
            DV_BLOCK=dv_block,
            TUNED_STATE=full_dv_profile,
            TAP_MAJOR=tap_major,
            # Reuse bounded address folding and on-chip transposition while
            # preserving the external FP32 [pool, Hv, Dk, Dv] state layout.
            OPTIMIZE_TILES=(
                full_dv_profile or (CORE_NUM == 2 and N > 1 and Hk == Hv == 16)
            ),
            zeus_enable_jit=enable_jit,
            zeus_strict=True,
        )
        return o

    sgl_fused_conv_recurrent_gdn_indexed_decode_kernel_bf16[(CORE_NUM,)](
        x, conv_weight, bias_arg, conv_state,
        g, beta, state_pool, cache_indices, o, x,
        float(scale), float(eps),
        N, N_pool, C, KD, Hk, Hv,
        HAS_BIAS=1 if has_bias else 0,
        SILU=1 if silu else 0,
        USE_QK_L2NORM=1 if use_qk_l2norm else 0,
        KERNEL_WIDTH=kernel_width,
        CORE_NUM=CORE_NUM,
        Dk=Dk, Dv=Dv, KV_GROUP=kv_group,
        HW_SIGMOID=1 if hw_sigmoid else (2 if _env_on("ZEUS_GDN_SIGMOID_ACCURATE") and _conv_mode(kernel_width) >= 4 else 0),
        FLAT_STATE=_conv_mode(kernel_width),
        NUM_VP=_num_vp(),
        FLAT_S_IO=_flat_s_io_width(Dk * Dv),
        HOIST_GB=1 if (kv_group == 2 and _env_on("ZEUS_GDN_HOIST_GBETA")) else 0,
        INT_ROUND=1 if _env_on("ZEUS_GDN_INT_ROUND") else 0,
        zeus_enable_jit=enable_jit,
        zeus_strict=True,
    )
    return o


def _conv_mode(kernel_width: int) -> int:
    """0 generic conv, 1 flat conv-state row, 2 = 1 plus a lane-dense SiLU,
    3 = 2 plus a lane-dense q/k L2 norm (reduction order may differ),
    4 = original conv-state traffic with every tap and all conv math on
    lane-dense rows (ZEUS_GDN_LANE_TAPS=1), 5 = 4 plus the lane-dense norm,
    6/7 = 4/5 with block tap loads (ZEUS_GDN_LANE_BLOCK=1; bias falls back to 4/5),
    8/9 = 6/7 writing the conv-state window with one block store (ZEUS_GDN_ONE_STORE=1)."""
    if kernel_width != 4:
        return 0
    lane_norm = _env_on("ZEUS_GDN_LANE_NORM")
    if _env_on("ZEUS_GDN_LANE_BLOCK"):
        if _env_on("ZEUS_GDN_ONE_STORE"):
            return 9 if lane_norm else 8
        return 7 if lane_norm else 6
    if _env_on("ZEUS_GDN_LANE_TAPS"):
        return 5 if lane_norm else 4
    if lane_norm:
        return 3
    if _env_on("ZEUS_GDN_LANE_CONV"):
        return 2
    return 1 if _flat_state_enabled() else 0


def _flat_state_enabled() -> bool:
    """ZEUS_GDN_FLAT_CONV_STATE=1: write the conv state advance as one flat row."""

    return os.environ.get("ZEUS_GDN_FLAT_CONV_STATE", "0").strip().lower() in {"1", "true", "yes", "on"}


def _flat_s_io_width(elems: int) -> int:
    """ZEUS_GDN_FLAT_STATE_IO=1: row width for the flat state load/store, 0 = off."""
    if not _env_on("ZEUS_GDN_FLAT_STATE_IO"):
        return 0
    for w in (2048, 1024, 512):
        if elems % w == 0:
            return w
    return 0


def _env_on(name: str) -> bool:

    return os.environ.get(name, "0").strip().lower() in {"1", "true", "yes", "on"}


def _num_vp():
    """ZEUS_GDN_NUM_VP: ``auto`` or 1..4 vector cores for the recurrent update.

    ``auto`` lets the compiler decide op by op; an exact count fails to compile
    when an op cannot be split that way ("exact local vp_policy=4 cannot be
    satisfied by VP split legality").
    """

    raw = os.environ.get("ZEUS_GDN_NUM_VP", "1").strip().lower()
    if raw == "auto":
        return "auto"
    try:
        n = int(raw)
    except ValueError:
        n = 1
    return min(max(n, 1), 4)


def fused_conv_recurrent_gdn_indexed_tlayout(
    x, conv_weight_t, conv_state_t, g, beta, state_pool, cache_indices,
    *, scale=None, eps: float = 1e-6, o=None, lane_norm: bool = False,
    transposed_state: bool = False, state_stored_transposed: bool = False,
    fresh_store: bool = False, int_round: bool = False, silu_mode: int = 0,
    wide_conv: bool = False,
    num_vp=None, enable_jit: bool = True,
):
    """Experiment: GDN decode with tap-major conv buffers.

    ``conv_weight_t`` is ``[4, C]`` bf16 and ``conv_state_t`` ``[N_pool, 3, C]``
    bf16 (the transposes of the usual ``[C, 4]`` / ``[N_pool, C, 3]``).  K=4,
    SiLU, q/k L2 norm, no bias. ``silu_mode=15`` preserves current CUDA
    BF16 convolution products and uses accurate SiLU; older modes retain their
    original FP32 product contract. Everything else as
    :func:`fused_conv_recurrent_gdn_indexed`.
    """
    from torch_zeus.zeus.indexing import as_kernel_index

    N, C = (int(v) for v in x.shape)
    N_pool, Hv, Dk, Dv = (int(v) for v in state_pool.shape)
    KD = (C - Hv * Dv) // 2
    Hk = KD // Dk
    assert tuple(conv_weight_t.shape) == (4, C) and conv_weight_t.is_contiguous()
    assert tuple(conv_state_t.shape) == (N_pool, 3, C) and conv_state_t.is_contiguous()
    cache_indices = as_kernel_index(cache_indices, op_name="gdn_tlayout", arg_name="cache_indices")
    if scale is None:
        scale = float(Dk) ** -0.5
    if o is None:
        o = torch.empty((N, Hv, Dv), dtype=torch.bfloat16, device=x.device)
    if N == 0:
        return o
    conv_out = torch.empty((N, C), dtype=torch.bfloat16, device=x.device) if wide_conv else x
    sgl_fused_conv_recurrent_gdn_indexed_decode_kernel_bf16[(CORE_NUM,)](
        x, conv_weight_t, x, conv_state_t,
        g, beta, state_pool, cache_indices, o, conv_out,
        float(scale), float(eps),
        N, N_pool, C, KD, Hk, Hv,
        HAS_BIAS=0, SILU=1, USE_QK_L2NORM=1, KERNEL_WIDTH=4,
        CORE_NUM=CORE_NUM, Dk=Dk, Dv=Dv, KV_GROUP=Hv // Hk, HW_SIGMOID=0,
        FLAT_STATE=15 if wide_conv else (14 if fresh_store else 13) if state_stored_transposed else (12 if transposed_state else (11 if lane_norm else 10)),
        NUM_VP=_num_vp() if num_vp is None else num_vp,
        FLAT_S_IO=0,
        HOIST_GB=1 if (Hv // Hk == 2 and _env_on("ZEUS_GDN_HOIST_GBETA")) else 0,
        INT_ROUND=1 if int_round else 0,
        SILU_MODE=silu_mode,
        HKPC=Hk // CORE_NUM,
        zeus_enable_jit=enable_jit,
        zeus_strict=True,
    )
    return o


# Recurrent update with packed ring history

# Qwen3.5-9B M1 recurrent GDN with persistent VK state and ring history.
#
# BF16 input/output projections remain separate and unchanged. Packing is an
# explicit CPU restore operation, never a hidden per-decode layout conversion.
# The state object owns FP32 VK bytes, BF16 planes, and per-slot ring cursors.

@triton.jit
def _silu(value, PWL_SILU: tl.constexpr):
    if PWL_SILU:
        bp = tl.zeus.scalars_to_tensor((-1.0000000200408773e+20, -12.0, -8.065832138061523, -6.659829616546631, -5.75800895690918, -5.078063011169434, -4.519955158233643, -4.034307956695557, -3.5894994735717773, -3.155827522277832, -2.668243885040283, -1.9976880550384521, -1.6987476348876953, -1.4727460145950317, -1.2822808027267456, -1.113703966140747, -0.9604495763778687, -0.8253088593482971, -0.7066095471382141, -0.6012325882911682, -0.5071169137954712, -0.42285558581352234, -0.34747031331062317, -0.2802766263484955, -0.2207978069782257, -0.16870683431625366, -0.12378545105457306, -0.085893914103508, -0.05494816228747368, -0.030901962891221046, -0.013733153231441975, -0.0034332275390625, 0.0, 0.0034332275390625, 0.013733153231441975, 0.030901962891221046, 0.05494816228747368, 0.085893914103508, 0.12378545105457306, 0.16870683431625366, 0.2207978069782257, 0.2802766263484955, 0.34747031331062317, 0.42285558581352234, 0.5071169137954712, 0.6012325882911682, 0.7066095471382141, 0.8253088593482971, 0.9604495763778687, 1.113703966140747, 1.2822808027267456, 1.4727460145950317, 1.6987476348876953, 1.9976880550384521, 2.668243885040283, 3.155827522277832, 3.5894994735717773, 4.034307956695557, 4.519955158233643, 5.078063011169434, 5.75800895690918, 6.659829616546631, 8.065832138061523, 12.0, 1.0000000200408773e+20))
        slope = tl.zeus.scalars_to_tensor((0.0, -0.0006250143051147461, -0.004260420799255371, -0.010645508766174316, -0.019600510597229004, -0.030889272689819336, -0.04420351982116699, -0.059111595153808594, -0.07494997978210449, -0.09053587913513184, -0.09770619869232178, -0.08048391342163086, -0.05322682857513428, -0.01973140239715576, 0.01884305477142334, 0.06163191795349121, 0.10670912265777588, 0.1515846848487854, 0.1950511932373047, 0.23655587434768677, 0.27568262815475464, 0.3121185898780823, 0.34563058614730835, 0.3760475516319275, 0.4032467007637024, 0.427142858505249, 0.44767916202545166, 0.4648199677467346, 0.47854459285736084, 0.48884230852127075, 0.4957084655761719, 0.4991416931152344, 0.5008583068847656, 0.5042915344238281, 0.5111576914787292, 0.5214554071426392, 0.5351800322532654, 0.5523208379745483, 0.572857141494751, 0.5967532992362976, 0.6239524483680725, 0.6543694138526917, 0.6878814101219177, 0.7243173718452454, 0.7634441256523132, 0.8049488067626953, 0.8484153151512146, 0.8932908773422241, 0.9383680820465088, 0.9811569452285767, 1.0197314023971558, 1.0532268285751343, 1.0804839134216309, 1.0977061986923218, 1.0905358791351318, 1.0749499797821045, 1.0591115951538086, 1.044203519821167, 1.0308892726898193, 1.019600510597229, 1.0106455087661743, 1.0042604207992554, 1.0006250143051147, 1.0))
        bias = tl.zeus.scalars_to_tensor((0.0, -0.007573859300464392, -0.03689642623066902, -0.07942000031471252, -0.13098296523094177, -0.18830803036689758, -0.24848784506320953, -0.30863162875175476, -0.36548349261283875, -0.414669930934906, -0.4338020980358124, -0.3993973433971405, -0.3530944287776947, -0.3037641644477844, -0.2543008625507355, -0.20664675533771515, -0.163352370262146, -0.12631617486476898, -0.09560232609510422, -0.07064836472272873, -0.050806526094675064, -0.03539937362074852, -0.023754950612783432, -0.015229785814881325, -0.009224272333085537, -0.005192828830331564, -0.002650733571499586, -0.001178442849777639, -0.0004243003495503217, -0.00010608115553623065, -1.1787054063461255e-05, 0.0, 0.0, -1.1787054063461255e-05, -0.00010608115553623065, -0.0004243003495503217, -0.001178442849777639, -0.002650733571499586, -0.005192828830331564, -0.009224272333085537, -0.015229785814881325, -0.023754950612783432, -0.03539937362074852, -0.050806526094675064, -0.07064836472272873, -0.09560232609510422, -0.12631617486476898, -0.163352370262146, -0.20664675533771515, -0.2543008625507355, -0.3037641644477844, -0.3530944287776947, -0.3993973433971405, -0.4338020980358124, -0.414669930934906, -0.36548349261283875, -0.30863162875175476, -0.24848784506320953, -0.18830803036689758, -0.13098296523094177, -0.07942000031471252, -0.03689642623066902, -0.007573859300464392, 0.0))
        lut = tl.zeus.make_pwlf(bp, slope, bias)
        activated = tl.zeus.pwlf(value, lut)
        return activated
    return value / (1.0 + tl.exp(-value))


@triton.jit
def _packed_conv_segment(X, WEIGHT, PLANES, slot, cursor, core,
                         source_column, packed_column,
                         C: tl.constexpr, CPC: tl.constexpr, CORES: tl.constexpr,
                         WIDTH: tl.constexpr, V_LAYOUT: tl.constexpr = False,
                         PWL_SILU: tl.constexpr = True):
    # CONTRACT: each core owns disjoint packed channels. The oldest plane is
    # overwritten only after all three old taps for this segment are loaded.
    # V is produced with its channels on W from the first load. An SRAM alias
    # cannot swap its channel axis with a later shape-changing reinterpret.
    if V_LAYOUT:
        SHAPE: tl.constexpr = (1, WIDTH, 1)
        STRIDES: tl.constexpr = (WIDTH, 1, 1)
        xp = tl.make_block_ptr(X, (1, C, 1), (C, 1, 1), (0, source_column, 0), SHAPE, (2, 1, 0))
    else:
        SHAPE: tl.constexpr = (1, 1, WIDTH)
        STRIDES: tl.constexpr = (WIDTH, WIDTH, 1)
        xp = tl.make_block_ptr(X, (1, 1, C), (C, C, 1), (0, 0, source_column), SHAPE, (2, 1, 0))
    x = tl.load(xp).to(tl.float32)
    base = PLANES + slot * 3 * CORES * CPC + core * CPC + packed_column
    stride = CORES * CPC
    p0 = base + cursor * stride
    p1 = base + ((cursor + 1) % 3) * stride
    p2 = base + ((cursor + 2) % 3) * stride
    h0 = tl.load(tl.make_block_ptr(p0, SHAPE, STRIDES, (0, 0, 0), SHAPE, (2, 1, 0))).to(tl.float32)
    h1 = tl.load(tl.make_block_ptr(p1, SHAPE, STRIDES, (0, 0, 0), SHAPE, (2, 1, 0))).to(tl.float32)
    h2 = tl.load(tl.make_block_ptr(p2, SHAPE, STRIDES, (0, 0, 0), SHAPE, (2, 1, 0))).to(tl.float32)
    wb = WEIGHT + core * 4 * CPC + packed_column
    w0 = tl.load(tl.make_block_ptr(wb, SHAPE, STRIDES, (0, 0, 0), SHAPE, (2, 1, 0))).to(tl.float32)
    w1 = tl.load(tl.make_block_ptr(wb + CPC, SHAPE, STRIDES, (0, 0, 0), SHAPE, (2, 1, 0))).to(tl.float32)
    w2 = tl.load(tl.make_block_ptr(wb + 2 * CPC, SHAPE, STRIDES, (0, 0, 0), SHAPE, (2, 1, 0))).to(tl.float32)
    w3 = tl.load(tl.make_block_ptr(wb + 3 * CPC, SHAPE, STRIDES, (0, 0, 0), SHAPE, (2, 1, 0))).to(tl.float32)
    value = ((h0 * w0 + h1 * w1) + h2 * w2) + x * w3
    # CONTRACT: directSiLU64 uses a caller-defined finite PWL fit, not
    # the unsupported silu preset. Exact CPU budgets and BF16 boundary stay.
    activated = _silu(value, PWL_SILU)
    tl.store(tl.make_block_ptr(p0, SHAPE, STRIDES, (0, 0, 0), SHAPE, (2, 1, 0)), x.to(tl.bfloat16))
    return activated.to(tl.bfloat16).to(tl.float32)


@triton.jit
def _packed_qk_conv_segment(X, WEIGHT, PLANES, slot, cursor, core,
                            KD: tl.constexpr, QC: tl.constexpr,
                            CPC: tl.constexpr, CORES: tl.constexpr,
                            PWL_SILU: tl.constexpr = True):
    # CONTRACT: the two rows are Q/K, not neighboring cores. X has KD row
    # pitch; packed taps/weights have QC pitch and disjoint oldest-plane writes.
    SHAPE: tl.constexpr = (1, 2, QC)
    STRIDES: tl.constexpr = (2 * QC, QC, 1)
    xp = tl.make_block_ptr(X + core * QC, SHAPE, (2 * KD, KD, 1),
                           (0, 0, 0), SHAPE, (2, 1, 0))
    x = tl.load(xp).to(tl.float32)
    base = PLANES + slot * 3 * CORES * CPC + core * CPC
    stride = CORES * CPC
    p0 = base + cursor * stride
    p1 = base + ((cursor + 1) % 3) * stride
    p2 = base + ((cursor + 2) % 3) * stride
    h0 = tl.load(tl.make_block_ptr(p0, SHAPE, STRIDES, (0, 0, 0), SHAPE, (2, 1, 0))).to(tl.float32)
    h1 = tl.load(tl.make_block_ptr(p1, SHAPE, STRIDES, (0, 0, 0), SHAPE, (2, 1, 0))).to(tl.float32)
    h2 = tl.load(tl.make_block_ptr(p2, SHAPE, STRIDES, (0, 0, 0), SHAPE, (2, 1, 0))).to(tl.float32)
    wb = WEIGHT + core * 4 * CPC
    w0 = tl.load(tl.make_block_ptr(wb, SHAPE, STRIDES, (0, 0, 0), SHAPE, (2, 1, 0))).to(tl.float32)
    w1 = tl.load(tl.make_block_ptr(wb + CPC, SHAPE, STRIDES, (0, 0, 0), SHAPE, (2, 1, 0))).to(tl.float32)
    w2 = tl.load(tl.make_block_ptr(wb + 2 * CPC, SHAPE, STRIDES, (0, 0, 0), SHAPE, (2, 1, 0))).to(tl.float32)
    w3 = tl.load(tl.make_block_ptr(wb + 3 * CPC, SHAPE, STRIDES, (0, 0, 0), SHAPE, (2, 1, 0))).to(tl.float32)
    value = ((h0 * w0 + h1 * w1) + h2 * w2) + x * w3
    # CONTRACT: directSiLU64 uses a caller-defined finite PWL fit, not
    # the unsupported silu preset. Exact CPU budgets and BF16 boundary stay.
    activated = _silu(value, PWL_SILU)
    tl.store(tl.make_block_ptr(p0, SHAPE, STRIDES, (0, 0, 0), SHAPE, (2, 1, 0)), x.to(tl.bfloat16))
    return activated.to(tl.bfloat16).to(tl.float32)


@triton.jit
def _static_value_tile(value, OFFSET: tl.constexpr, DV_TILE: tl.constexpr):
    # Specialize the literal static-loop offset before creating the view.
    # No dynamic alignment assertion substitutes for an unknown head index.
    return tl.zeus.sram_subview(value, (0, 0, OFFSET), (1, 1, DV_TILE)).reshape(DV_TILE)


@triton.jit
def sgl_gdn_packed_vk_state_kernel(X, WEIGHT, PLANES, CURSOR, G, BETA, STATE_VK, INDEX, OUTPUT,
                            SCALE: tl.constexpr, EPS: tl.constexpr,
                            POOL: tl.constexpr, C: tl.constexpr, Hk: tl.constexpr, Hv: tl.constexpr,
                            Dk: tl.constexpr, Dv: tl.constexpr, CORE_NUM: tl.constexpr,
                            DV_TILE: tl.constexpr, PWL_SILU: tl.constexpr):
    ztl.parallel_executor_hint()
    # One token per launch; complete per-core head slabs stay independent.
    # Each slot retains its own history cursor across subsequent launches.
    CORES: tl.constexpr = CORE_NUM
    tl.static_assert(Hk % CORES == 0 and Hv % Hk == 0)
    tl.static_assert(Dk == 128 and Dv == 128 and Dv % DV_TILE == 0)
    tl.static_assert(DV_TILE == Dv)
    tl.static_assert(DV_TILE % 4 == 0)
    core = tl.program_id(0)
    slot = tl.load(tl.make_block_ptr(INDEX, (1, 1), (1, 1), (0, 0), (1, 1), (1, 0)))
    slot = tl.reshape(slot, ()).to(tl.int32)
    if slot >= 0:
        if slot < POOL:
            cursor = tl.load(tl.make_block_ptr(CURSOR, (1, POOL), (POOL, 1), (0, slot), (1, 1), (1, 0)))
            cursor = tl.reshape(cursor, ()).to(tl.int32)
            if cursor >= 0:
                if cursor < 3:
                    KPC: tl.constexpr = Hk // CORES
                    VPC: tl.constexpr = Hv // CORES
                    GROUP: tl.constexpr = Hv // Hk
                    PREFETCH_RAW: tl.constexpr = DV_TILE == Dv and VPC > 1
                    KD: tl.constexpr = Hk * Dk
                    QC: tl.constexpr = KPC * Dk
                    VC: tl.constexpr = VPC * Dv
                    CPC: tl.constexpr = 2 * QC + VC
                    qk = _packed_qk_conv_segment(X, WEIGHT, PLANES, slot, cursor, core,
                                                KD, QC, CPC, CORES, PWL_SILU)
                    v = _packed_conv_segment(X, WEIGHT, PLANES, slot, cursor, core,
                                             2 * KD + core * VC, 2 * QC, C, CPC, CORES, VC,
                                             PWL_SILU=PWL_SILU)
                    qk = tl.reshape(qk, (1, 2 * KPC, Dk))
                    # The normalizing multiply owns the full-C rows before
                    # slicing; do not slice across the input reshape's alias.
                    qk_normalized = qk * tl.rsqrt(tl.sum(qk * qk, axis=2, keep_dims=True) + EPS)
                    q = tl.zeus.sram_subview(qk_normalized, (0, 0, 0), (1, KPC, Dk))
                    k = tl.zeus.sram_subview(qk_normalized, (0, KPC, 0), (1, KPC, Dk))
                    q = q * SCALE
                    # CONTRACT: only full-Dv static head slices are admitted.
                    # These owned F32 values remain immutable through all head
                    # consumers; no input or persistent plane becomes scratch.
                    # Each core owns VPC gate values. One vector exp retains the
                    # same per-element recipe while sharing its parameter epoch;
                    # singleton gathers copy exact FP32 words into scalar inputs.
                    G_TILE: tl.constexpr = triton.next_power_of_2(VPC)
                    gate_values = tl.load(tl.make_block_ptr(G + core * VPC,
                                                           (VPC,), (1,), (0,), (G_TILE,), (0,)),
                                          boundary_check=(0,), padding_option='zero')
                    betas = tl.load(tl.make_block_ptr(BETA + core * VPC,
                                                     (VPC,), (1,), (0,), (G_TILE,), (0,)),
                                    boundary_check=(0,), padding_option='zero')
                    decays = tl.exp(gate_values)
                    if PREFETCH_RAW:
                        # CONTRACT: full-Dv lookahead stays inside this core's
                        # contiguous value heads, including key-group boundaries.
                        first_hv = core * VPC
                        first_sp = tl.make_block_ptr(STATE_VK + (slot * Hv + first_hv) * Dv * Dk,
                                                     (DV_TILE, Dk), (Dk, 1), (0, 0),
                                                     (DV_TILE, Dk), (1, 0))
                        prefetched_state = tl.load(first_sp)
                    # Independent head chains become visible to the existing
                    # VP splitter while every pool address stays device-derived.
                    for hk in tl.static_range(0, KPC):
                        # The static view retains the same complete K row and
                        # F32 words previously stored to and read from GDG.
                        qr = tl.zeus.sram_subview(q, (0, hk, 0), (1, 1, Dk)).reshape(1, Dk)
                        kr = tl.zeus.sram_subview(k, (0, hk, 0), (1, 1, Dk)).reshape(1, Dk)
                        for group in tl.static_range(0, GROUP):
                            local_hv = hk * GROUP + group
                            hv = core * VPC + local_hv
                            head_index = tl.full((1,), local_hv, tl.int32)
                            decay = tl.gather(decays, head_index, axis=0).reshape(1, 1)
                            beta = tl.gather(betas, head_index, axis=0)
                            # Static slices preserve the compiler's proven
                            # FP32 16-byte alignment for each V tile.
                            for dv in tl.static_range(0, Dv, DV_TILE):
                                # Slice the existing contiguous C owner before
                                # flattening; never view across a head reshape.
                                vt = _static_value_tile(v, (hk * GROUP + group) * Dv + dv, DV_TILE)
                                sp = tl.make_block_ptr(STATE_VK + (slot * Hv + hv) * Dv * Dk + dv * Dk,
                                                       (DV_TILE, Dk), (Dk, 1), (0, 0), (DV_TILE, Dk), (1, 0))
                                # CONTRACT: only the qualified DV128/Dk128 tile
                                # requests four state executors. Elementwise products
                                # may split V rows or K columns; each K reduction,
                                # FP32 boundary and persistent writer stays intact;
                                # other DV tiles retain the previous default policy.
                                if DV_TILE == 128:
                                    # Reassociate only this qualified tile. Keep raw state
                                    # live until the separately rounded decay/update pair.
                                    if PREFETCH_RAW:
                                        # Preserve the current SSA value through update
                                        # while an independent next-head read is live.
                                        raw_state = prefetched_state
                                        if local_hv + 1 < VPC:
                                            next_sp = tl.make_block_ptr(STATE_VK + (slot * Hv + hv + 1) * Dv * Dk,
                                                                        (DV_TILE, Dk), (Dk, 1), (0, 0),
                                                                        (DV_TILE, Dk), (1, 0))
                                            prefetched_state = tl.load(next_sp)
                                    else:
                                        raw_state = tl.load(sp)
                                    product = raw_state * kr
                                else:
                                    state = tl.load(sp) * decay
                                    product = state * kr
                                if DV_TILE == 128:
                                    product = ztl.vp_hint(product, num_vp=4)
                                estimate = tl.sum(product, axis=1)
                                if DV_TILE == 128:
                                    # Match the prefix policy so the closed TreeC/scalar
                                    # recipe can retain each row's FP32 boundary.
                                    estimate = ztl.vp_hint(estimate, num_vp=4)
                                    estimate = estimate * decay.reshape(())
                                    estimate = ztl.vp_hint(estimate, num_vp=4)
                                delta = beta * (vt - estimate)
                                if DV_TILE == 128:
                                    # A 128-element vector avoids four-executor launch overhead.
                                    delta = ztl.vp_hint(delta, num_vp=1)
                                outer = delta[:, None] * kr
                                if DV_TILE == 128:
                                    outer = ztl.vp_hint(outer, num_vp=4)
                                    # Keep P as Add input zero for the closed FP32
                                    # Mul/Sum1 recipe; this is not a fused multiply-add.
                                    state = raw_state * decay
                                    state = ztl.vp_hint(state, num_vp=4)
                                updated = state + outer
                                if DV_TILE == 128:
                                    updated = ztl.vp_hint(updated, num_vp=4)
                                # Both consumers read updated. A store may overlap
                                # the output reduction, but cannot reuse its bank.
                                tl.store(sp, updated)
                                output_product = updated * qr
                                if DV_TILE == 128:
                                    output_product = ztl.vp_hint(output_product, num_vp=4)
                                reduced = tl.sum(output_product, axis=1)
                                if DV_TILE == 128:
                                    reduced = ztl.vp_hint(reduced, num_vp=4)
                                output = reduced.to(tl.bfloat16).reshape(1, DV_TILE)
                                op = tl.make_block_ptr(OUTPUT + hv * Dv + dv, (1, DV_TILE), (DV_TILE, 1),
                                                       (0, 0), (1, DV_TILE), (1, 0))
                                tl.store(op, output)
    # A device-loaded validity condition is not statically uniform. Keep this
    # rendezvous unconditional, then advance the cursor with one core only.
    tl.zeus.barrier()
    if core == 0:
        if slot >= 0:
            if slot < POOL:
                cp = tl.make_block_ptr(CURSOR, (1, POOL), (POOL, 1), (0, slot), (1, 1), (1, 0))
                cursor_after = tl.reshape(tl.load(cp), ()).to(tl.int32)
                if cursor_after >= 0:
                    if cursor_after < 3:
                        tl.store(cp, tl.full((1, 1), (cursor_after + 1) % 3, tl.int32))


@dataclass(frozen=True)
class PackedGdnState:
    """Explicit persistent ABI; canonical state cannot masquerade as this type."""

    planes: torch.Tensor
    state_vk: torch.Tensor
    cursor: torch.Tensor
    weight: torch.Tensor
    inverse: torch.Tensor  # CPU-only restore/export metadata, never a kernel input.

    def to(self, device):
        return PackedGdnState(self.planes.to(device), self.state_vk.to(device),
                              self.cursor.to(device), self.weight.to(device), self.inverse)

    def clone(self):
        return PackedGdnState(self.planes.clone(), self.state_vk.clone(),
                              self.cursor.clone(), self.weight, self.inverse)

    def canonical(self):
        """Explicit diagnostic export. No decode call invokes this readback."""
        planes = self.planes.cpu()
        cursor = self.cursor.cpu().long()
        order = (torch.arange(3)[None, :] + cursor[:, None]) % 3
        slots = torch.arange(planes.shape[0])[:, None]
        ordered = planes[slots, order]
        conv = ordered[:, :, self.inverse].transpose(1, 2).contiguous()
        return {'conv': conv, 'rec': self.state_vk.cpu().transpose(-1, -2).contiguous()}


def _packed_channel_permutation():
    """CPU restore ordering shared by the kernel packer and model pool writer."""
    kd, qc, vc = 2048, 1024, 2048
    return torch.cat([torch.cat((torch.arange(core * qc, (core + 1) * qc),
                                torch.arange(kd + core * qc, kd + (core + 1) * qc),
                                torch.arange(2 * kd + core * vc, 2 * kd + (core + 1) * vc)))
                      for core in range(2)])


def pack_gdn_state(conv, state, conv_weight):
    """Restore canonical CPU pools once into the qualified TP1/Hv32 VK ABI."""
    if any(value.device.type != 'cpu' for value in (conv, state, conv_weight)):
        raise ValueError('pack_gdn_state requires canonical CPU tensors')
    if conv.dtype != torch.bfloat16 or state.dtype != torch.float32 or conv_weight.dtype != torch.bfloat16:
        raise ValueError('GDN history/weights must be BF16 and recurrent state FP32')
    if state.ndim != 4 or tuple(state.shape[1:]) != (32, 128, 128):
        raise ValueError('packed GDN requires canonical [pool,32,128,128] state')
    pool = state.shape[0]
    if pool <= 0 or tuple(conv.shape) != (pool, 8192, 3) or tuple(conv_weight.shape) != (8192, 4):
        raise ValueError('packed GDN requires Qwen9B C8192/K4 history and weights')
    # Per-core [Q(8 heads), K(8 heads), V(16 heads)] contiguous ownership.
    permutation = _packed_channel_permutation()
    planes = conv[:, permutation].permute(0, 2, 1).contiguous()
    weight = conv_weight[permutation].reshape(2, 4096, 4).transpose(1, 2).contiguous()
    return PackedGdnState(planes, state.transpose(-1, -2).contiguous(),
                          torch.zeros(pool, dtype=torch.int32), weight, torch.argsort(permutation))


def fused_conv_recurrent_gdn_packed(x, packed, g, beta, indices, *, scale=None, eps=1e-6,
                                     out=None, silu_mode='pwl', _fusion=None):
    """One decode row, device-derived slot, FP32 state and BF16 output.

    Invalid slots leave both state and a caller-provided output untouched.
    The caller must retain this packed layout for the whole decode lifetime.
    """
    if not isinstance(packed, PackedGdnState):
        raise TypeError('packed must be created by pack_gdn_state')
    if silu_mode not in ('pwl', 'exact'):
        raise ValueError('silu_mode must be pwl or exact')
    if x.device.type != 'zeus' or x.dtype != torch.bfloat16 or tuple(x.shape) != (1, 8192) or not x.is_contiguous():
        raise ValueError('packed GDN requires one contiguous Zeus BF16 C8192 row')
    state, planes, cursor, weight = packed.state_vk, packed.planes, packed.cursor, packed.weight
    if state.ndim != 4 or state.shape[0] < 1:
        raise ValueError('packed recurrent state requires a nonempty four-dimensional pool')
    pool = state.shape[0]
    expected = [(state, (pool, 32, 128, 128), torch.float32),
                (planes, (pool, 3, 8192), torch.bfloat16),
                (cursor, (pool,), torch.int32), (weight, (2, 4, 4096), torch.bfloat16),
                (g, (1, 32), torch.float32), (beta, (1, 32), torch.float32),
                (indices, (1,), torch.int32)]
    for value, shape, dtype in expected:
        if value.shape != shape or value.dtype != dtype or value.device != x.device or not value.is_contiguous():
            raise ValueError(f'invalid packed GDN argument: expected {shape}, {dtype}, {x.device}')
    if out is None:
        out = torch.empty((1, 32, 128), dtype=torch.bfloat16, device=x.device)
    if out.shape != (1, 32, 128) or out.dtype != torch.bfloat16 or out.device != x.device or not out.is_contiguous():
        raise ValueError('out must be contiguous Zeus BF16 [1,32,128]')
    start, end = out.data_ptr(), out.data_ptr() + out.numel() * out.element_size()
    for value in (x, state, planes, cursor, weight, g, beta, indices):
        lo, hi = value.data_ptr(), value.data_ptr() + value.numel() * value.element_size()
        if start < hi and lo < end:
            raise ValueError('packed GDN output must not overlap inputs or persistent state')
    launch_or_prepare(sgl_gdn_packed_vk_state_kernel, (2,), _fusion,
        x, weight, planes, cursor, g, beta, state, indices, out,
        SCALE=128 ** -0.5 if scale is None else float(scale), EPS=float(eps),
        POOL=int(pool), C=8192, Hk=16, Hv=32, Dk=128, Dv=128,
        CORE_NUM=2, DV_TILE=128, PWL_SILU=silu_mode == 'pwl',
        zeus_enable_jit=True, zeus_strict=True)
    return out


# Gated normalization and output projection

# Zeus Triton-JIT ``rms_silu_gated_o_proj`` — fused SiLU-gated RMSNorm + o_proj.
#
# Gated-DeltaNet (Qwen3.5 / Qwen3.6 ``linear_attn``) output tail, chain step 3:
#
#     out = bf16( rmsnorm_per_head(o) * norm_weight * silu(z) ) @ o_proj.T
#
# This is the GDN twin of ``rms_gated_o_proj``. Two deliberate differences from
# the KDA op, both forced by the model:
#
# 1. **Gate activation is SiLU, not sigmoid.**  KDA uses ``sigmoid(gproj)``;
#    Qwen's ``RMSNormGated`` uses ``silu(z) = z * sigmoid(z)``
#    (sglang ``fla/layernorm_gated.rms_norm_ref``, ``norm_before_gate=True``).
# 2. **One bf16 materialization, weight before the gate.**  The reference is
#    ``out = (x*rstd*weight) * silu(z)`` evaluated in fp32 and cast once at the
#    end.  The KDA op instead casts twice (``bf16(rmsnorm*sigmoid)`` then
#    ``bf16(* gamma)``) to preserve its own historical two-op chain; copying that
#    here would introduce rounding the model does not have.
#
# For legacy untagged weights, Strategy A (split-output, redundant-norm, no reduce)
# is unchanged from the KDA twin: the 2 cores split the o_proj OUTPUT rows H (core c owns out cols
# ``[c*H/2, (c+1)*H/2)``); each core recomputes the FULL ``normed`` (cheap) and
# contracts the full P for its output half.  The halves are disjoint columns of
# ``out`` → no reduce kernel.
#
# ``o``/``z`` are bf16 ``[M, P]`` (P = num_v_heads * head_v_dim); optional
# ``o_norm_weight`` is bf16 ``[Dv]``; ``o_proj`` is a LocalMem weight ``[H, P]``;
# ``out`` is bf16 ``[M, H]``.  P/Hv/Dv are compile-time (one variant per config).

#!/usr/bin/env python3


PACK_BLOCK_N = 128       # LocalMem row split/padding granularity; physical ABI
PROFILE_BLOCK_N = 1024   # wide compute tile when the packed row split is unchanged


#: token tile 收窄（``BLOCK_M = token_tile(M, BLOCK_M)``）只在这些 hidden size 上
#: 标定过。这是**白名单不是规则**：见 ``token_tile`` 的 docstring —— 某 shared-expert
#: 形状上单行 tile 反而回退 2.71×，所以新形状必须先做一次「收窄前后逐位相同 + 更快」
#: 的实测，才允许加进来。
#:   * 2560 —— Qwen3.5-4B
#:   * 1024 —— Qwen3.5-0.8B
_TOKEN_TILE_HIDDEN = (1024, 2560)


def _pad_output_block_n(x: int) -> int:
    return (x + PACK_BLOCK_N - 1) // PACK_BLOCK_N * PACK_BLOCK_N


def _effective_core_num(n: int, core_num: int) -> int:
    return 1 if core_num == 2 and n <= PACK_BLOCK_N else core_num


def _runtime_n_per_core_for_block(n: int, core_num: int, block_n: int) -> int:
    if core_num == 1:
        return n
    return ((n + core_num - 1) // core_num + block_n - 1) // block_n * block_n


def _runtime_n_per_core(n: int, core_num: int) -> int:
    return _runtime_n_per_core_for_block(n, core_num, PACK_BLOCK_N)


def _select_compute_block_n(hidden_size: int, core_num: int) -> int:
    """Use the wide tile whenever it preserves the packed row-split ABI."""
    if (
        core_num == CORE_NUM
        and _runtime_n_per_core_for_block(hidden_size, core_num, PROFILE_BLOCK_N)
        == _runtime_n_per_core(hidden_size, core_num)
    ):
        return PROFILE_BLOCK_N
    return PACK_BLOCK_N


@triton.jit
def _rsgop_n_per_core_kernel(N, CORE_NUM: tl.constexpr, BLOCK_N: tl.constexpr):
    if CORE_NUM == 1:
        return N
    return tl.cdiv(tl.cdiv(N, CORE_NUM), BLOCK_N) * BLOCK_N


@triton.jit
def sgl_rms_silu_gated_o_proj_kernel(
    o_ptr,                   # [M, P] bf16  recurrent output
    z_ptr,                   # [M, P] bf16  SiLU gate (in_proj_z output)
    o_norm_weight_ptr,       # [Dv] bf16, read only when HAS_O_NORM_WEIGHT
    w_desc_ptr,              # *i64  2-core o_proj weight [H, P] descriptor
    out_ptr,                 # [M, H] bf16
    M, H, eps,
    CORE_NUM: tl.constexpr,   # participating cores (1 for Hv == 1, otherwise 2)
    BLOCK_M: tl.constexpr,
    BLOCK_N: tl.constexpr,
    P: tl.constexpr,         # contraction width = Hv*Dv
    Hv: tl.constexpr,        # value heads
    Dv: tl.constexpr,        # head dim (RMS reduction extent)
    WEIGHT_ROW_ALIGN: tl.constexpr,
    HAS_O_NORM_WEIGHT: tl.constexpr,
    HEAD_EXCHANGE: tl.constexpr = False,
):
    if HEAD_EXCHANGE:
        """Head-parallel normalization with one bidirectional activation exchange."""
        tl.static_assert(BLOCK_M == 1, "one token per tile is required")
        HEADS_PER_CORE: tl.constexpr = triton.cdiv(Hv, CORE_NUM)
        HEAD_BLOCK: tl.constexpr = triton.next_power_of_2(HEADS_PER_CORE)
        D_BLOCK: tl.constexpr = triton.next_power_of_2(
            Dv if Dv >= WEIGHT_ROW_ALIGN else WEIGHT_ROW_ALIGN)
        core_id = tl.program_id(0)
        w = tl.load(w_desc_ptr + core_id).to(tl.pointer_type(tl.bfloat16))
        K_SHARD: tl.constexpr = HEAD_BLOCK * D_BLOCK
        # One token per tile. Block-pointer bounds select whole heads without
        # vector predicates involving core_id (unsupported by this Zeus lowering).
        head_start = core_id * HEADS_PER_CORE
        gamma = tl.full((D_BLOCK,), 1.0, tl.float32)
        if HAS_O_NORM_WEIGHT:
            gamma_tpl = tl.make_block_ptr(
                base=o_norm_weight_ptr, shape=(Dv,), strides=(1,), offsets=(0,),
                block_shape=(D_BLOCK,), order=(0,),
            )
            gamma = tl.load(gamma_tpl, boundary_check=(0,), padding_option="zero").to(tl.float32)
        K_FULL: tl.constexpr = CORE_NUM * K_SHARD
        n_per_core = _rsgop_n_per_core_kernel(H, CORE_NUM, BLOCK_N)
        weight_rows = tl.cdiv(n_per_core, BLOCK_N) * BLOCK_N
        n_offset = core_id * n_per_core
        valid_n = tl.maximum(0, tl.minimum(n_per_core, H - n_offset))
        out_tpl = tl.make_block_ptr(
            base=out_ptr, shape=(M, H), strides=(H, 1),
            offsets=(0, 0), block_shape=(BLOCK_M, BLOCK_N), order=(1, 0),
        )
        for m_block in tl.range(M):
            m_start = m_block * BLOCK_M
            if Hv == CORE_NUM * HEAD_BLOCK:
                # Uniform head shards: run the vector prologue on the whole tile.
                row_start = m_start * Hv + head_start
                row_end = (m_start + 1) * Hv
                o_tpl = tl.make_block_ptr(base=o_ptr, shape=(row_end, Dv), strides=(Dv, 1),
                                         offsets=(0, 0), block_shape=(HEAD_BLOCK, D_BLOCK), order=(1, 0))
                z_tpl = tl.make_block_ptr(base=z_ptr, shape=(row_end, Dv), strides=(Dv, 1),
                                         offsets=(0, 0), block_shape=(HEAD_BLOCK, D_BLOCK), order=(1, 0))
                o = tl.load(tl.advance(o_tpl, (row_start, 0)), boundary_check=(0, 1), padding_option="zero").to(tl.float32)
                z = tl.load(tl.advance(z_tpl, (row_start, 0)), boundary_check=(0, 1), padding_option="zero").to(tl.float32)
                rstd = tl.rsqrt(tl.sum(o * o, axis=1) * (1.0 / Dv) + eps)
                gate = z * tl.zeus.sigmoid(z, approx="fast", seg_num=64)
                normed = (o * rstd[:, None]) * gamma[None, :] * gate
            else:
                normed = tl.zeros((HEAD_BLOCK, D_BLOCK), tl.float32)
                for head in tl.static_range(HEADS_PER_CORE):
                    row_start = m_start * Hv + core_id * HEADS_PER_CORE + head
                    # Keep padded-head loads nonempty for GuardEmptyCore. The
                    # duplicated tail slot has zero projection weights in pack().
                    row_start = tl.minimum(row_start, (m_start + 1) * Hv - 1)
                    row_end = (m_start + 1) * Hv
                    o_tpl = tl.make_block_ptr(base=o_ptr, shape=(row_end, Dv), strides=(Dv, 1),
                                             offsets=(0, 0), block_shape=(1, D_BLOCK), order=(1, 0))
                    z_tpl = tl.make_block_ptr(base=z_ptr, shape=(row_end, Dv), strides=(Dv, 1),
                                             offsets=(0, 0), block_shape=(1, D_BLOCK), order=(1, 0))
                    o = tl.load(tl.advance(o_tpl, (row_start, 0)), boundary_check=(0, 1), padding_option="zero").to(tl.float32)
                    z = tl.load(tl.advance(z_tpl, (row_start, 0)), boundary_check=(0, 1), padding_option="zero").to(tl.float32)
                    rstd = tl.rsqrt(tl.sum(o * o, axis=1) * (1.0 / Dv) + eps)
                    gate = z * tl.zeus.sigmoid(z, approx="fast", seg_num=64)
                    value = (o * rstd[:, None]) * gamma[None, :] * gate
                    normed = tl.zeus.sram_update_subview(normed, value, (head, 0))
            normed = normed.to(tl.bfloat16)
            if CORE_NUM == 2:
                # Keep the local BF16 value; sync returns only the peer tile.
                # Preserve the original K order on both cores, including padding.
                # Both cores participate even when one owns no output rows.
                peer = tl.zeus.sync(normed)
                combined = tl.zeros((CORE_NUM * HEAD_BLOCK, D_BLOCK), tl.bfloat16)
                combined = tl.zeus.sram_update_subview(
                    combined, normed, (core_id * HEAD_BLOCK, 0))
                combined = tl.zeus.sram_update_subview(
                    combined, peer, ((1 - core_id) * HEAD_BLOCK, 0))
                activation = tl.reshape(combined, (BLOCK_M, K_FULL))
            else:
                activation = tl.reshape(normed, (BLOCK_M, K_SHARD))
            if valid_n > 0:
                for n_start in tl.range(0, weight_rows, BLOCK_N):
                    weight_tpl = tl.make_block_ptr(
                        base=w, shape=(weight_rows, K_FULL), strides=(K_FULL, 1),
                        offsets=(0, 0), block_shape=(BLOCK_N, K_FULL), order=(1, 0),
                    )
                    weight = tl.load(tl.advance(weight_tpl, (n_start, 0)),
                                     memory_type="weight", boundary_check=(0, 1),
                                     padding_option="zero")
                    if P == 4096 and Hv == 32 and Dv == 128 and BLOCK_N == 2048:
                        result = pe_dot(activation, tl.trans(weight), "KC", 1, 8, 32)
                    else:
                        result = tl.dot(activation, tl.trans(weight), out_dtype=tl.float32)
                    tl.store(tl.advance(out_tpl, (m_start, n_offset + n_start)),
                             result.to(tl.bfloat16), boundary_check=(0, 1))

            if CORE_NUM == 2:
                # Finish consumption before either core reuses the exchanged tile.
                tl.zeus.barrier()
    else:
        core_id = tl.program_id(axis=0)
        w = tl.load(w_desc_ptr + core_id).to(tl.pointer_type(tl.bfloat16))

        n_per_core = _rsgop_n_per_core_kernel(H, CORE_NUM, BLOCK_N)
        n_core_offset = core_id * n_per_core
        valid_n = tl.maximum(0, tl.minimum(n_per_core, H - n_core_offset))
        total_n_blocks = tl.cdiv(valid_n, BLOCK_N)
        total_m_blocks = tl.cdiv(M, BLOCK_M)
        pkstride = tl.cdiv(P, WEIGHT_ROW_ALIGN) * WEIGHT_ROW_ALIGN   # = P (P is 64-aligned)

        # o/z are viewed as [M*Hv, Dv] — each row is one (token, head), which is
        # exactly the row-level RMSNorm layout (o[M,P] == o[M*Hv,Dv] in memory), so
        # the per-head RMS is a plain 2-D reduce over Dv (axis=1) with no reshape on
        # the load side.
        MHv: tl.constexpr = BLOCK_M * Hv
        o_tpl = tl.make_block_ptr(
            base=o_ptr, shape=(M * Hv, Dv), strides=(Dv, 1), offsets=(0, 0),
            block_shape=(MHv, Dv), order=(1, 0),
        )
        z_tpl = tl.make_block_ptr(
            base=z_ptr, shape=(M * Hv, Dv), strides=(Dv, 1), offsets=(0, 0),
            block_shape=(MHv, Dv), order=(1, 0),
        )
        out_tpl = tl.make_block_ptr(
            base=out_ptr, shape=(M, H), strides=(H, 1), offsets=(0, 0),
            block_shape=(BLOCK_M, BLOCK_N), order=(1, 0),
        )
        if HAS_O_NORM_WEIGHT:
            o_norm_weight = tl.load(
                tl.make_block_ptr(
                    base=o_norm_weight_ptr, shape=(Dv,), strides=(1,), offsets=(0,),
                    block_shape=(Dv,), order=(0,),
                ),
                boundary_check=(0,), padding_option="zero",
            ).to(tl.float32)

        for m_block in tl.range(total_m_blocks):
            m_start = m_block * BLOCK_M

            # ── SiLU-gated RMSNorm prologue → normed [BLOCK_M, P] (computed once,
            #    reused across this core's output tiles; both cores recompute it) ──
            row0 = m_start * Hv
            o2 = tl.load(tl.advance(o_tpl, (row0, 0)),
                         boundary_check=(0, 1), padding_option="zero").to(tl.float32)
            z2 = tl.load(tl.advance(z_tpl, (row0, 0)),
                         boundary_check=(0, 1), padding_option="zero").to(tl.float32)
            ss = tl.sum(o2 * o2, axis=1)                      # [MHv]  per-(token,head)
            rms = tl.rsqrt(ss * (1.0 / Dv) + eps)             # [MHv]
            # silu(z) = z * sigmoid(z); the 64-segment Method-1 fast sigmoid is the
            # same intrinsic the conv SiLU uses, keeping one activation contract.
            gate2 = z2 * tl.zeus.sigmoid(z2, approx="fast", seg_num=64)
            normed_f32 = o2 * rms[:, None]
            if HAS_O_NORM_WEIGHT:
                normed_f32 = normed_f32 * o_norm_weight[None, :]
            # Single bf16 materialization at the end — matches rms_norm_ref, which
            # keeps the whole norm*weight*gate product in fp32 and casts once.
            normed2 = (normed_f32 * gate2).to(tl.bfloat16)
            # Back to [BLOCK_M, P] for the o_proj contraction (only reshape needed).
            normed = tl.reshape(normed2, (BLOCK_M, P))

            # ── o_proj GEMM: contract full P, output this core's H tiles ──
            for n_block in tl.range(total_n_blocks):
                lo = n_block * BLOCK_N
                w_off = lo.to(tl.int64) * pkstride
                w_tpl = tl.make_block_ptr(
                    base=w + w_off, shape=(BLOCK_N, P), strides=(P, 1),
                    offsets=(0, 0), block_shape=(BLOCK_N, P), order=(1, 0),
                )
                wt = tl.load(w_tpl, memory_type="weight",
                             boundary_check=(0, 1), padding_option="zero")
                acc = tl.dot(normed, tl.trans(wt), out_dtype=tl.float32)
                tl.store(tl.advance(out_tpl, (m_start, n_core_offset + lo)),
                         acc.to(tl.bfloat16), boundary_check=(0, 1))


def pack_gdn_output_projection(o_proj, Dv, *, core_num: int = CORE_NUM):
    """Pack head-exchange weights while retaining explicit single-core support."""
    from torch_zeus.zeus import local_memory as lm

    H, P = (int(v) for v in o_proj.shape)
    Dv = int(Dv)
    assert (
        o_proj.ndim == 2
        and o_proj.dtype == torch.bfloat16
        and o_proj.is_contiguous()
    ), "o_proj must be contiguous bf16 [H, P]"
    assert core_num in (1, 2), core_num
    assert Dv > 0, Dv
    assert P % Dv == 0, (P, Dv)
    assert H > 0 and P > 0, (H, P)
    Hv = P // Dv
    active_core_num = min(_effective_core_num(H, core_num), Hv)
    heads_per_core = (Hv + active_core_num - 1) // active_core_num
    head_block = triton.next_power_of_2(heads_per_core)
    d_block = max(WEIGHT_ROW_ALIGN, triton.next_power_of_2(Dv))
    k_full = active_core_num * head_block * d_block
    n_per_core = _runtime_n_per_core(H, active_core_num)
    weight_rows = _pad_output_block_n(n_per_core)
    cores = []
    for core in range(active_core_num):
        start = core * n_per_core
        count = max(0, min(n_per_core, H - start))
        slab = torch.zeros((weight_rows, active_core_num, head_block, d_block),
                           dtype=o_proj.dtype, device=o_proj.device)
        for source in range(active_core_num):
            first = source * heads_per_core
            heads = min(heads_per_core, Hv - first)
            if count:
                slab[:count, source, :heads, :Dv].copy_(
                    o_proj[start:start + count, first * Dv:(first + heads) * Dv]
                    .reshape(count, heads, Dv))
        cores.append(lm.to_local_mem(slab.reshape(weight_rows, k_full),
                                    kind="weight", Tr=1, Tc=1,
                                    num_cores=1, core_id=core))
    if active_core_num == 1:
        packed = cores[0]
    else:
        packed = lm.LocalMemTensor._make_partitioned(
            cores, original_shape=(active_core_num * weight_rows, k_full), partition="row")
    packed._zeus_core_num = active_core_num
    lm.set_logical_shape(packed, (H, P))
    packed._rsgop_meta = (H, P, Hv, Dv, n_per_core)
    packed._rsgop_layout = "head_exchange_h"
    return packed


def rms_silu_gated_o_proj(
    o,
    z,
    w,
    eps,
    *,
    o_norm_weight=None,
    out=None,
    enable_jit: bool = True,
    _fusion=None,
):
    """Fused SiLU-gated RMSNorm + optional learned RMS weight + out_proj.

    ``o``: ``[M, P]`` bf16 recurrent output.  ``z``: ``[M, P]`` bf16 gate.
    ``w``: LocalMem weight from :func:`pack`.  ``o_norm_weight``: optional bf16
    ``[Dv]``; ``None`` means weight = 1.  Returns ``out`` ``[M, H]`` bf16.
    New packs share head-normalized activations between cores; untagged packs
    from the upstream implementation retain their original kernel and layout.
    """

    assert o.ndim == 2 and o.dtype == torch.bfloat16 and o.is_contiguous()
    assert z.shape == o.shape and z.dtype == torch.bfloat16 and z.is_contiguous()
    assert torch.zeus.local_memory.is_local_mem_tensor(w)
    meta = getattr(w, "_rsgop_meta", None)
    assert meta is not None, "w must come from rms_silu_gated_o_proj.pack"
    H, P, Hv, Dv, _n_per_core = meta
    M, Pin = (int(v) for v in o.shape)
    assert Pin == P, (Pin, P)
    core_num = int(getattr(w, "_zeus_core_num", CORE_NUM))
    layout = getattr(w, "_rsgop_layout", None)
    if layout not in (None, "head_exchange_h"):
        raise ValueError("weight pack layout is incompatible; repack o_proj")
    compute_block_n = _select_compute_block_n(H, core_num)
    if (M, H, Hv, Dv, core_num) == (1, 4096, 32, 128, 2):
        compute_block_n = 2048
    # The 0.8B B1 profile has 512 packed output rows per core.
    # A full shard avoids four smaller contractions without repacking weights.
    if (M, H, Hv, Dv, core_num) == (1, 1024, 16, 128, 2):
        compute_block_n = 512
    kernel_n_per_core = _runtime_n_per_core_for_block(H, core_num, compute_block_n)
    assert kernel_n_per_core == _n_per_core, (
        "compute BLOCK_N must preserve the packed n_per_core ABI, got "
        f"H={H}, core_num={core_num}, packed={_n_per_core}, "
        f"compute={kernel_n_per_core}, BLOCK_N={compute_block_n}"
    )
    has_o_norm_weight = o_norm_weight is not None
    if has_o_norm_weight:
        assert (
            o_norm_weight.ndim == 1
            and tuple(o_norm_weight.shape) == (Dv,)
            and o_norm_weight.dtype == torch.bfloat16
            and o_norm_weight.is_contiguous()
            and o_norm_weight.device == o.device
        ), "o_norm_weight must be contiguous bf16 [Dv] on o.device"
        o_norm_weight_arg = o_norm_weight
    else:
        # Valid aligned pointer; compile-time flag guarantees it is never read.
        o_norm_weight_arg = o

    if out is None:
        out = torch.empty((M, H), dtype=torch.bfloat16, device=o.device)
    else:
        assert (
            tuple(out.shape) == (M, H)
            and out.dtype == torch.bfloat16
            and out.is_contiguous()
            and out.device == o.device
        )
    if M == 0:
        return out

    # Old untagged packs use the upstream kernel and its original row layout.
    # New packs distribute normalization across heads and exchange BF16 tiles.
    packed_k = (core_num * triton.next_power_of_2(triton.cdiv(Hv, core_num))
                * max(WEIGHT_ROW_ALIGN, triton.next_power_of_2(Dv)))
    # Without K padding the new pack is byte-compatible with upstream rows.
    # Use the upstream token tile for wider batches to avoid per-token sync.
    head_exchange = layout == "head_exchange_h" and (M == 1 or packed_k != P)
    block_m = (1 if head_exchange else
               token_tile(M, BLOCK_M) if H in _TOKEN_TILE_HIDDEN else BLOCK_M)
    launch_or_prepare(sgl_rms_silu_gated_o_proj_kernel, (core_num,), _fusion,
        o, z, o_norm_weight_arg, w, out, M, H, float(eps),
        CORE_NUM=core_num,
        BLOCK_M=block_m,
        BLOCK_N=compute_block_n,
        P=P, Hv=Hv, Dv=Dv, WEIGHT_ROW_ALIGN=WEIGHT_ROW_ALIGN,
        HAS_O_NORM_WEIGHT=1 if has_o_norm_weight else 0,
        HEAD_EXCHANGE=head_exchange,
        zeus_enable_jit=enable_jit, zeus_strict=True,
    )
    return out


rms_silu_gated_o_proj.pack = pack_gdn_output_projection


# Fused decode with optional pre-normalization

def fused_gdn_decode(hidden, input_weight, packed_state, indices, output_weight,
                     *, o_norm_weight=None, scale=None, eps=1e-6,
                     silu_mode='pwl', out=None, _fusion=None):
    """TP1/B1/H4096 with the arithmetic of the three-stage packed path.

    Weights use the existing input/output packers. Explicitly pack state once
    and retain it across tokens. Layer pre-attention Norm remains external.
    """
    if tuple(hidden.shape) != (1, 4096) or hidden.device.type != 'zeus':
        raise ValueError('fused GDN requires a single Zeus H4096 decode row')
    if not isinstance(packed_state, PackedGdnState):
        raise TypeError('fused GDN requires explicit PackedGdnState')
    if tuple(getattr(input_weight, '_gdn_in_meta', ())[:5]) != (8192, 4096, 32, 128, 4096):
        raise ValueError('fused GDN input weight must have the qualified 9B geometry')
    if (tuple(getattr(output_weight, '_rsgop_meta', ())) != (4096, 4096, 32, 128, 2048)
            or getattr(output_weight, '_zeus_core_num', None) != 2
            or getattr(output_weight, '_rsgop_layout', None) != 'head_exchange_h'):
        raise ValueError('fused GDN requires the two-core 9B head-exchange output pack')
    fusion = GdnDecodeFusion() if _fusion is None else _fusion
    qkv, g, z, beta = linear_bf16_gdn_in(hidden, input_weight, _fusion=fusion)
    recurrent = fused_conv_recurrent_gdn_packed(
        qkv, packed_state, g, beta, indices, scale=scale, eps=eps,
        silu_mode=silu_mode, _fusion=fusion)
    result = rms_silu_gated_o_proj(
        recurrent.reshape(1, 4096), z, output_weight, eps,
        o_norm_weight=o_norm_weight, out=out, _fusion=fusion)
    fusion.run()
    return result


# Share the weight-first matrix schedule with standalone decode Norms.
@triton.jit
def sgl_qw35_gdn_pre_norm_kernel(hidden, weight, normalized, residual, eps,
                                CORE_NUM: tl.constexpr, ADD: tl.constexpr,
                                WEIGHT_OFFSET: tl.constexpr):
    tl.static_assert(CORE_NUM == 2)
    ztl.parallel_executor_hint()
    # The existing single-row Norm owns core zero. The outer fused kernel's
    # unconditional barrier drains its stores before both projection cores read.
    if tl.program_id(0) == 0:
        if ADD:
            _fused_add_rmsnorm_single_row(hidden, residual, weight, 4096, eps,
                                         WEIGHT_OFFSET, 4096, PARALLEL_HINT=False)
        else:
            _norm_matrix_4096(hidden, weight, normalized, residual, eps,
                              WEIGHT_OFFSET, ADD, PARALLEL_HINT=False)


def fused_norm_gdn_decode(hidden, norm_weight, input_weight, packed_state,
                          indices, output_weight, *, residual=None, norm_out=None,
                          norm_eps=None, norm_weight_offset=0.0,
                          o_norm_weight=None, scale=None, eps=1e-6,
                          silu_mode='pwl', out=None):
    """Fuse pre-attention RMSNorm/Add RMSNorm and the three GDN stages.

    With residual=None, write RMSNorm to norm_out (allocated if omitted).
    With a residual, materialize BF16(hidden + residual) into residual, then
    normalize that BF16 value into hidden in place, as fused_add_rmsnorm does.
    In that case norm_out must be omitted or be the same buffer as hidden.
    Norm weights use weight + norm_weight_offset; norm_eps defaults to eps.
    Returns the GDN output. Packed state advances once per eager/graph replay.
    """

    def row(value, label, shape):
        if (not isinstance(value, torch.Tensor) or tuple(value.shape) != shape
                or value.dtype != torch.bfloat16 or value.device != hidden.device
                or not value.is_contiguous()):
            raise ValueError(f'{label} must be contiguous Zeus BF16 {shape} on hidden.device')

    def overlaps(first, second):
        start, end = first.data_ptr(), first.data_ptr() + first.numel() * first.element_size()
        other = second.data_ptr()
        return start < other + second.numel() * second.element_size() and other < end

    if not isinstance(hidden, torch.Tensor) or hidden.device.type != 'zeus':
        raise ValueError('fused Norm/GDN requires a Zeus hidden tensor')
    row(hidden, 'hidden', (1, 4096))
    row(norm_weight, 'norm_weight', (4096,))
    if not isinstance(packed_state, PackedGdnState):
        raise TypeError('fused Norm/GDN requires explicit PackedGdnState')
    add = residual is not None
    if add:
        row(residual, 'residual', (1, 4096))
        if overlaps(hidden, residual) or overlaps(norm_weight, hidden) or overlaps(norm_weight, residual):
            raise ValueError('Add RMSNorm input, residual and norm weight must be disjoint')
        if norm_out is not None:
            row(norm_out, 'norm_out', (1, 4096))
            if norm_out.data_ptr() != hidden.data_ptr():
                raise ValueError('Add RMSNorm writes normalized hidden in place')
        normalized = hidden
    else:
        normalized = torch.empty_like(hidden) if norm_out is None else norm_out
        row(normalized, 'norm_out', (1, 4096))
        if overlaps(normalized, norm_weight):
            raise ValueError('Norm output must not overlap its weight')
    if out is not None:
        row(out, 'out', (1, 4096))
        protected = [hidden, normalized, norm_weight, packed_state.planes,
                     packed_state.state_vk, packed_state.cursor, packed_state.weight]
        if add:
            protected.append(residual)
        if any(overlaps(out, value) for value in protected):
            raise ValueError('GDN output must not overwrite Norm buffers or persistent state')
    fusion = GdnDecodeFusion(pre_norm=True)
    launch_or_prepare(sgl_qw35_gdn_pre_norm_kernel, (2,), fusion,
                      hidden, norm_weight, normalized, residual if add else hidden,
                      float(eps if norm_eps is None else norm_eps), CORE_NUM=2,
                      ADD=add, WEIGHT_OFFSET=float(norm_weight_offset))
    return fused_gdn_decode(
        normalized, input_weight, packed_state, indices, output_weight,
        o_norm_weight=o_norm_weight, scale=scale, eps=eps, silu_mode=silu_mode,
        out=out, _fusion=fusion)


# TP4 shifted history and recurrent state buffers

_LAYOUT = 'qw35_tp4_shifted_taps_vk_v1'


def _mark(conv, state):
    pair = object()
    for value in (conv, state):
        value._qw35_tp4_layout = _LAYOUT
        value._qw35_tp4_pair = pair


def uses_packed_tp4(conv, state):
    a = getattr(conv, '_qw35_tp4_layout', None)
    b = getattr(state, '_qw35_tp4_layout', None)
    if a is None and b is None:
        return False
    if (a != _LAYOUT or b != _LAYOUT
            or getattr(conv, '_qw35_tp4_pair', None) is not getattr(state, '_qw35_tp4_pair', None)):
        raise ValueError('TP4 history and state must come from the same prepared buffers')
    return True


def _permutation():
    return torch.cat([
        torch.cat((torch.arange(core * 256, (core + 1) * 256),
                   torch.arange(512 + core * 256, 512 + (core + 1) * 256),
                   torch.arange(1024 + core * 512, 1024 + (core + 1) * 512)))
        for core in range(2)
    ])


@dataclass
class GdnTp4Buffers:
    """Own the packed representation; restore/export are explicit boundaries.

    Tensor names, dtypes and logical shapes match the original GDN interface.
    The history storage is [pool,tap,packed_channel]; recurrent storage is VK.
    Three complete shifted planes require no cursor or extra kernel argument.
    """

    conv_state: torch.Tensor
    state: torch.Tensor
    inverse: torch.Tensor

    def to(self, device):
        conv, state = self.conv_state.to(device), self.state.to(device)
        _mark(conv, state)
        return GdnTp4Buffers(conv, state, self.inverse)

    def clone(self):
        conv, state = self.conv_state.clone(), self.state.clone()
        _mark(conv, state)
        return GdnTp4Buffers(conv, state, self.inverse)

    def canonical(self):
        pool = self.state.shape[0]
        planes = self.conv_state.cpu().reshape(pool, 3, 2048)
        conv = planes[:, :, self.inverse].transpose(1, 2).contiguous()
        rec = self.state.cpu().transpose(-1, -2).contiguous()
        return {'conv': conv, 'rec': rec}

    def copy_slot(self, destination, source):
        pool = self.state.shape[0]
        if not (0 <= destination < pool and 0 <= source < pool):
            raise IndexError('TP4 state slot out of range')
        if destination != source:
            self.conv_state[destination].copy_(self.conv_state[source])
            self.state[destination].copy_(self.state[source])
        return self

    def reset_slot(self, slot):
        if not 0 <= slot < self.state.shape[0]:
            raise IndexError('TP4 state slot out of range')
        self.conv_state[slot].zero_()
        self.state[slot].zero_()
        return self


def prepare_gdn_tp4_state(conv, state):
    """Copy canonical CPU state once, before Decode; retain the returned owner."""
    if not isinstance(conv, torch.Tensor) or not isinstance(state, torch.Tensor):
        raise TypeError('history and state must be tensors')
    if conv.device.type != 'cpu' or state.device.type != 'cpu':
        raise ValueError('prepare canonical CPU state before Decode')
    if conv.dtype != torch.bfloat16 or state.dtype != torch.float32:
        raise ValueError('TP4 history must be BF16 and recurrent state FP32')
    if (state.ndim != 4 or state.shape[0] <= 0
            or tuple(state.shape[1:]) != (8, 128, 128)
            or tuple(conv.shape) != (state.shape[0], 2048, 3)):
        raise ValueError('expected history [pool,2048,3] and state [pool,8,128,128]')
    if (getattr(conv, '_qw35_tp4_layout', None) is not None
            or getattr(state, '_qw35_tp4_layout', None) is not None):
        raise ValueError('state is already prepared; export canonical tensors first')
    pool = state.shape[0]
    permutation = _permutation()
    planes = conv[:, permutation].permute(0, 2, 1).contiguous()
    conv_buffer = planes.reshape(pool, 2048, 3)
    state_buffer = state.transpose(-1, -2).clone(memory_format=torch.contiguous_format)
    _mark(conv_buffer, state_buffer)
    return GdnTp4Buffers(conv_buffer, state_buffer, torch.argsort(permutation))


# TP4 input projection

@triton.jit
def _store_view(SOURCE, DEST, BEGIN: tl.constexpr, COLUMN: tl.constexpr,
                WIDTH: tl.constexpr, DEST_WIDTH: tl.constexpr):
    view = tl.zeus.sram_subview(SOURCE, (0, BEGIN), (4, WIDTH))
    ptr = tl.make_block_ptr(DEST, (4, DEST_WIDTH), (DEST_WIDTH, 1),
                            (0, COLUMN), (4, WIDTH), (1, 0))
    tl.store(ptr, view)


@triton.jit
def sgl_gdn_tp4_fullk_gate8_input(
    a_ptr, w_desc_ptr, qkv_ptr, z_ptr, g_ptr, beta_ptr, dt_bias_ptr, a_exp_ptr,
    M, H, C: tl.constexpr, VD: tl.constexpr, Hv: tl.constexpr,
    qkv_pc: tl.constexpr, z_pc: tl.constexpr, CORE_NUM: tl.constexpr,
    BLOCK_M: tl.constexpr, BLOCK_N: tl.constexpr, BLOCK_K: tl.constexpr,
    WEIGHT_ROW_ALIGN: tl.constexpr, H_STATIC: tl.constexpr = 0,
    RESIDENT_H4096: tl.constexpr = False, PROJECTION_TILES: tl.constexpr = 2,
    PACKED_QKV: tl.constexpr = False,
    OUTPUT_TILE: tl.constexpr = 2048,
):
    tl.static_assert(CORE_NUM == 2 and BLOCK_M == 4 and BLOCK_K == 4096)
    tl.static_assert(C == 2048 and VD == 1024 and Hv == 8)
    tl.static_assert(qkv_pc == 1664 and z_pc == 1024 and H_STATIC == 4096)
    core = tl.program_id(0)
    weight = tl.load(w_desc_ptr + core).to(tl.pointer_type(tl.bfloat16))
    ap = tl.make_block_ptr(a_ptr, (4, 4096), (4096, 1), (0, 0),
                           (4, 4096), (1, 0))
    wp = tl.make_block_ptr(weight, (1664, 4096), (4096, 1), (0, 0),
                           (OUTPUT_TILE, 4096), (1, 0))
    a0 = tl.load(ap)
    w0 = tl.load(wp, memory_type='weight', boundary_check=(0,), padding_option='zero')
    p0 = tl.dot(a0, tl.trans(w0), out_dtype=tl.float32)
    result = p0
    rounded = ztl.vp_hint(result.to(tl.bfloat16), num_vp=4)
    if core == 0:
        if PACKED_QKV:
            _store_view(rounded, qkv_ptr, 0, 0, 256, 2048)
            _store_view(rounded, qkv_ptr, 512, 256, 256, 2048)
            _store_view(rounded, qkv_ptr, 1024, 512, 512, 2048)
            _store_view(rounded, qkv_ptr, 256, 1024, 256, 2048)
            _store_view(rounded, qkv_ptr, 768, 1280, 256, 2048)
            _store_view(rounded, qkv_ptr, 1536, 1536, 128, 2048)
        else:
            _store_view(rounded, qkv_ptr, 0, 0, 1024, 2048)
            _store_view(rounded, qkv_ptr, 1024, 1024, 512, 2048)
            _store_view(rounded, qkv_ptr, 1536, 1536, 128, 2048)
    else:
        _store_view(rounded, qkv_ptr, 0, 1664, 256, 2048)
        _store_view(rounded, qkv_ptr, 256, 1920, 128, 2048)
        _store_view(rounded, z_ptr, 384, 0, 1024, 1024)
        a = tl.zeus.sram_subview(result, (0, 1408), (4, 8))
        b = tl.zeus.sram_subview(result, (0, 1536), (4, 8))
        dt = tl.load(tl.make_block_ptr(dt_bias_ptr, (8,), (1,), (0,), (8,), (0,)),
                     boundary_check=(0,), padding_option='zero')
        ae = tl.load(tl.make_block_ptr(a_exp_ptr, (8,), (1,), (0,), (8,), (0,)),
                     boundary_check=(0,), padding_option='zero')
        g = -ae[None, :] * tl.zeus.softplus(a + dt[None, :])
        beta = tl.zeus.sigmoid(b, approx='fast', seg_num=64)
        gp = tl.make_block_ptr(g_ptr, (4, 8), (8, 1), (0, 0), (4, 8), (1, 0))
        bp = tl.make_block_ptr(beta_ptr, (4, 8), (8, 1), (0, 0), (4, 8), (1, 0))
        tl.store(gp, g, boundary_check=(1,))
        tl.store(bp, beta, boundary_check=(1,))


# TP4 convolution and recurrent update

def _prepare_tp4_bs8_conv_weight(weight):
    """Pack canonical BF16 taps per core and reuse a versioned result."""
    try:
        version = weight._version
    except RuntimeError:
        version = None
    cached = getattr(weight, '_gdn_bs8_conv_tap_cache', None)
    if version is not None and cached is not None and cached[0] == version:
        return cached[1]

    source = weight.detach().cpu()
    shards = []
    for core in range(2):
        channels = torch.cat((source[core * 256:(core + 1) * 256],
                              source[512 + core * 256:512 + (core + 1) * 256],
                              source[1024 + core * 512:1024 + (core + 1) * 512]), dim=0)
        shards.append(channels.transpose(0, 1).contiguous())
    result = torch.stack(shards).reshape_as(source).to(device=weight.device)
    if version is not None:
        weight._gdn_bs8_conv_tap_cache = (version, result)
    return result


@triton.jit
def _load_tp4_bs8_conv_weights(WEIGHT, core):
    base = WEIGHT + core * 4096
    w0 = tl.load(tl.make_block_ptr(base, (8, 128), (128, 1), (0, 0), (8, 128), (1, 0)))
    w1 = tl.load(tl.make_block_ptr(base + 1024, (8, 128), (128, 1), (0, 0), (8, 128), (1, 0)))
    w2 = tl.load(tl.make_block_ptr(base + 2048, (8, 128), (128, 1), (0, 0), (8, 128), (1, 0)))
    w3 = tl.load(tl.make_block_ptr(base + 3072, (8, 128), (128, 1), (0, 0), (8, 128), (1, 0)))
    return w0, w1, w2, w3


@triton.jit
def _load_tp4_bs8_conv_history(base):
    h0 = tl.load(tl.make_block_ptr(base, (8, 128), (128, 1), (0, 0), (8, 128), (1, 0)))
    h1 = tl.load(tl.make_block_ptr(base + 2048, (8, 128), (128, 1), (0, 0), (8, 128), (1, 0)))
    h2 = tl.load(tl.make_block_ptr(base + 4096, (8, 128), (128, 1), (0, 0), (8, 128), (1, 0)))
    return h0, h1, h2


@triton.jit
def _convolve_tp4_bs8_direct_taps(X, PLANES, slot, core, weights, PREPARED_X, HISTORY=()):
    base = PLANES + slot * 6144 + core * 1024
    if len(HISTORY) == 3:
        h0, h1, h2 = HISTORY
    else:
        if len(HISTORY) == 1:
            h0 = HISTORY[0]
        else:
            h0 = tl.load(tl.make_block_ptr(base, (8, 128), (128, 1), (0, 0), (8, 128), (1, 0)))
        h1 = tl.load(tl.make_block_ptr(base + 2048, (8, 128), (128, 1), (0, 0), (8, 128), (1, 0)))
        h2 = tl.load(tl.make_block_ptr(base + 4096, (8, 128), (128, 1), (0, 0), (8, 128), (1, 0)))
    x = PREPARED_X
    w0, w1, w2, w3 = weights
    p0 = ztl.vp_hint(h0.to(tl.float32) * w0, num_vp=4)
    p1 = ztl.vp_hint(h1.to(tl.float32) * w1, num_vp=4)
    p2 = ztl.vp_hint(h2.to(tl.float32) * w2, num_vp=4)
    p3 = ztl.vp_hint(x.to(tl.float32) * w3, num_vp=4)
    s01 = ztl.vp_hint(p0 + p1, num_vp=2)
    s23 = ztl.vp_hint(p2 + p3, num_vp=2)
    result = ztl.vp_hint(s01 + s23, num_vp=2)
    result = ztl.vp_hint(_silu(result, True).to(tl.bfloat16), num_vp=1)
    tl.store(tl.make_block_ptr(base, (8, 128), (128, 1), (0, 0), (8, 128), (1, 0)), h1)
    tl.store(tl.make_block_ptr(base + 2048, (8, 128), (128, 1), (0, 0), (8, 128), (1, 0)), h2)
    tl.store(tl.make_block_ptr(base + 4096, (8, 128), (128, 1), (0, 0), (8, 128), (1, 0)), x)
    return (tl.zeus.sram_subview(result, (0, 0), (4, 128)),
            tl.zeus.sram_subview(result, (4, 0), (4, 128)))


@triton.jit
def _collect_head_output(buffer, value, ROW: tl.constexpr):
    return tl.zeus.sram_update_subview(buffer, value, (ROW, 0))


@triton.jit
def _decayed_estimate(raw, key, decay):
    product = ztl.vp_hint(raw * key, num_vp=4)
    reduced = ztl.vp_hint(tl.sum(product, axis=1), num_vp=4)
    return ztl.vp_hint(reduced * decay.reshape(()), num_vp=4)


@triton.jit
def _delta_from_decayed_estimate(estimate, decay, value, beta):
    return ztl.vp_hint(beta * (value - estimate), num_vp=1)


@triton.jit
def canonical_tp4_weights(WEIGHT, core):
    qk = tl.load(tl.make_block_ptr(
        WEIGHT + core * 256 * 4,
        (2, 2, 128, 4), (512 * 4, 128 * 4, 4, 1),
        (0, 0, 0, 0), (2, 2, 128, 4), (3, 2, 1, 0)))
    qk = tl.permute(qk, (0, 1, 3, 2)).reshape(4, 4, 128)
    value = tl.load(tl.make_block_ptr(
        WEIGHT + (1024 + core * 512) * 4,
        (4, 128, 4), (512, 4, 1), (0, 0, 0), (4, 128, 4), (2, 1, 0)))
    value = tl.permute(value, (0, 2, 1))
    result = tl.zeus.sram_empty((8, 4, 128), tl.bfloat16)
    result = tl.zeus.sram_update_subview(result, qk, (0, 0, 0))
    return tl.zeus.sram_update_subview(result, value, (4, 0, 0))


@triton.jit
def shifted_conv_all(X, PLANES, slot, core, weights, PREPARED_X):
    base = PLANES + slot * 6144 + core * 1024
    shape: tl.constexpr = (8, 1, 128)
    stride: tl.constexpr = (128, 128, 1)
    h0 = tl.load(tl.make_block_ptr(base, shape, stride, (0, 0, 0), shape, (2, 1, 0)))
    h1 = tl.load(tl.make_block_ptr(base + 2048, shape, stride, (0, 0, 0), shape, (2, 1, 0)))
    h2 = tl.load(tl.make_block_ptr(base + 4096, shape, stride, (0, 0, 0), shape, (2, 1, 0)))
    x = tl.load(tl.make_block_ptr(X + core * 1024, shape, stride, (0, 0, 0), shape, (2, 1, 0)))
    taps = tl.zeus.sram_empty((8, 4, 128), tl.bfloat16)
    taps = tl.zeus.sram_update_subview(taps, h0, (0, 0, 0))
    taps = tl.zeus.sram_update_subview(taps, h1, (0, 1, 0))
    taps = tl.zeus.sram_update_subview(taps, h2, (0, 2, 0))
    taps = tl.zeus.sram_update_subview(taps, x, (0, 3, 0))
    product = ztl.vp_hint(taps.to(tl.float32) * weights.to(tl.float32), num_vp=2)
    result = tl.sum(product, axis=1)
    result = ztl.vp_hint(_silu(result, True).to(tl.bfloat16), num_vp=1)
    # The old snapshots retire before their own storage is overwritten. Each
    # plane is a full contiguous per-core slab, without three-element rows.
    tl.store(tl.make_block_ptr(base, (8, 128), (128, 1), (0, 0), (8, 128), (1, 0)), h1.reshape(8, 128))
    tl.store(tl.make_block_ptr(base + 2048, (8, 128), (128, 1), (0, 0), (8, 128), (1, 0)), h2.reshape(8, 128))
    tl.store(tl.make_block_ptr(base + 4096, (8, 128), (128, 1), (0, 0), (8, 128), (1, 0)), PREPARED_X)
    return (tl.zeus.sram_subview(result, (0, 0), (4, 128)),
            tl.zeus.sram_subview(result, (4, 0), (4, 128)))


@triton.jit
def _pair_outer(delta, key):
    return ztl.vp_hint(delta[:, None] * key, num_vp=4)

@triton.jit
def _pair_update(raw, decay, outer):
    scaled = ztl.vp_hint(raw * decay, num_vp=4)
    return ztl.vp_hint(scaled + outer, num_vp=4)

@triton.jit
def _pair_output(updated, query, DV: tl.constexpr, FP32_OUTPUT_SLAB: tl.constexpr=False, RAW_OUTPUT: tl.constexpr=False, HEAD_ROUND: tl.constexpr=False):
    if RAW_OUTPUT:
        product = ztl.vp_hint(updated * query, num_vp=4)
        return ztl.vp_hint(tl.sum(product, axis=1), num_vp=4)
    else:
        product = ztl.vp_hint(updated * query, num_vp=4)
        reduced = ztl.vp_hint(tl.sum(product, axis=1), num_vp=4)
        # Keep the compact Tree-C result private until the single-vector scale;
        # a four-lane tree cannot directly target the strided head-output slab.
        if HEAD_ROUND:
            output = ztl.vp_hint((reduced * 128 ** (-0.5)).to(tl.bfloat16), num_vp=1)
            return output.reshape(1, DV)
        else:
            reduced = ztl.vp_hint(reduced * 128 ** (-0.5), num_vp=1)
            if FP32_OUTPUT_SLAB:
                output = reduced
            else:
                output = ztl.vp_hint(reduced.to(tl.bfloat16), num_vp=1)
            return output.reshape(1, DV)

@triton.jit
def _gdn_final_projection_with_state(ACTIVATION, WEIGHT_DESC, OUTPUT,
                                     PENDING_STATE_BASE, PENDING_STATE_VALUE):
    core = tl.program_id(0)
    weight = tl.load(WEIGHT_DESC + core).to(tl.pointer_type(tl.bfloat16))
    activation = tl.load(tl.make_block_ptr(ACTIVATION,
        (2, 1024), (1024, 1), (0, 0), (2, 1024), (1, 0)))
    w = tl.load(tl.make_block_ptr(weight, (2048, 1024), (1024, 1),
        (0, 0), (2048, 1024), (1, 0)), memory_type='weight')
    projected = tl.dot(activation, tl.trans(w), out_dtype=tl.float32)
    pending_sp = tl.make_block_ptr(PENDING_STATE_BASE, (64, 128), (128, 1),
        (0, 0), (64, 128), (1, 0))
    tl.store(pending_sp, PENDING_STATE_VALUE)
    tl.store(tl.make_block_ptr(OUTPUT, (2, 4096), (4096, 1),
        (0, core * 2048), (2, 2048), (1, 0)), projected.to(tl.bfloat16))


@triton.jit
def sgl_gdn_tp4_tap_native_narrow_schedule(X, PLANES, STATE_VK, OUTPUT, Z, NORM_GAMMA, PREPARED_SLOT, EPS: tl.constexpr, POOL: tl.constexpr, Hk: tl.constexpr, Hv: tl.constexpr, Dk: tl.constexpr, Dv: tl.constexpr, CORE_NUM: tl.constexpr, DV_TILE: tl.constexpr, PREPARED_DECAYS=0, PREPARED_BETAS=0, QW0=0, LAST_ROW: tl.constexpr=False, FIRST_ROW: tl.constexpr=False, RAW_RECURRENT=0, DIRECT_TAP_CONV: tl.constexpr=False, WRITE_RAW_RECURRENT: tl.constexpr=True, X_PRELOADED=0, HAS_X_PRELOADED: tl.constexpr=False, HISTORY=0, VALID_PAIR: tl.constexpr=False, OUTER_HINT: tl.constexpr=False, NORM_VP: tl.constexpr=1, EMIT_FINAL_OUTPUT: tl.constexpr=False, FINAL_WEIGHT=0, FINAL_OUT=0, SCALE_SCHEDULE: tl.constexpr=0, HEAD_ROUND: tl.constexpr=False, FINAL_LANES: tl.constexpr=0):
    if not OUTER_HINT:
        ztl.parallel_executor_hint()
    CONV_ACT_VPS: tl.constexpr = 0
    CORES: tl.constexpr = CORE_NUM
    tl.static_assert(Hk % CORES == 0 and Hv % Hk == 0)
    tl.static_assert(Dk == 128 and Dv == 128 and (Dv % DV_TILE == 0))
    tl.static_assert(DV_TILE == Dv)
    tl.static_assert(DV_TILE % 4 == 0)
    core = tl.program_id(0)
    slot = PREPARED_SLOT
    if HAS_X_PRELOADED:
        prepared_x = X_PRELOADED
    else:
        prepared_x = tl.load(tl.make_block_ptr(X + core * 1024, (8, 128), (128, 1), (0, 0), (8, 128), (1, 0)))
    # BS8 keeps row state local; checked DMA dependencies order its accesses.
    # The tile-end fence still publishes both cores output and next input.
    if not FIRST_ROW and not DIRECT_TAP_CONV:
        tl.zeus.barrier()
    FAST_SLOT_RANGE: tl.constexpr = DIRECT_TAP_CONV and POOL > 0 and POOL <= 2147483647
    if FAST_SLOT_RANGE:
        slot_in_range = slot.to(tl.uint32) < POOL
    valid = True if VALID_PAIR else (slot_in_range if FAST_SLOT_RANGE else ((slot >= 0) & (slot < POOL)))
    if valid:
        KPC: tl.constexpr = Hk // CORES
        VPC: tl.constexpr = Hv // CORES
        GROUP: tl.constexpr = Hv // Hk
        PREFETCH_RAW: tl.constexpr = DV_TILE == Dv and VPC > 1
        KD: tl.constexpr = Hk * Dk
        QC: tl.constexpr = KPC * Dk
        VC: tl.constexpr = VPC * Dv
        CPC: tl.constexpr = 2 * QC + VC
        decays = PREPARED_DECAYS
        betas = PREPARED_BETAS
        if DIRECT_TAP_CONV:
            qk, v = _convolve_tp4_bs8_direct_taps(X, PLANES, slot, core, QW0, prepared_x, HISTORY)
        else:
            qk, v = shifted_conv_all(X, PLANES, slot, core, QW0, prepared_x)
        qk = ztl.vp_hint(qk.to(tl.float32), num_vp=1)
        qk = tl.reshape(qk, (2 * KPC, Dk))
        qk_normalized = qk * tl.rsqrt(tl.sum(qk * qk, axis=1, keep_dims=True) + EPS)
        q = tl.zeus.sram_subview(qk_normalized, (0, 0), (KPC, Dk))
        k = tl.zeus.sram_subview(qk_normalized, (KPC, 0), (KPC, Dk))
        v = ztl.vp_hint(v.to(tl.float32), num_vp=1)
        if HEAD_ROUND:
            local_outputs = tl.zeus.sram_empty((VPC, Dv), tl.bfloat16)
        else:
            local_outputs = tl.zeus.sram_empty((VPC, Dv), tl.float32)
        if PREFETCH_RAW:
            first_hv = core * VPC
            first_sp = tl.make_block_ptr(STATE_VK + (slot * Hv + first_hv) * Dv * Dk, (DV_TILE, Dk), (Dk, 1), (0, 0), (DV_TILE, Dk), (1, 0))
            prefetched_state = tl.load(first_sp)
        for hk in tl.static_range(0, KPC):
            qr = tl.zeus.sram_subview(q, (hk, 0), (1, Dk))
            kr = tl.zeus.sram_subview(k, (hk, 0), (1, Dk))
            tl.static_assert(GROUP == 2 and DV_TILE == Dv)
            h0 = hk * GROUP
            h1 = hk * GROUP + 1
            sp0 = tl.make_block_ptr(STATE_VK + (slot * Hv + core * VPC + h0) * Dv * Dk, (Dv, Dk), (Dk, 1), (0, 0), (Dv, Dk), (1, 0))
            sp1 = tl.make_block_ptr(STATE_VK + (slot * Hv + core * VPC + h1) * Dv * Dk, (Dv, Dk), (Dk, 1), (0, 0), (Dv, Dk), (1, 0))
            raw0 = prefetched_state
            raw1 = tl.load(sp1)
            d0 = tl.gather(decays, tl.full((1,), h0, tl.int32), axis=0).reshape(1, 1)
            d1 = tl.gather(decays, tl.full((1,), h1, tl.int32), axis=0).reshape(1, 1)
            b0 = tl.gather(betas, tl.full((1,), h0, tl.int32), axis=0)
            b1 = tl.gather(betas, tl.full((1,), h1, tl.int32), axis=0)
            v0 = tl.zeus.sram_subview(v, (h0, 0), (1, Dv)).reshape(Dv)
            v1 = tl.zeus.sram_subview(v, (h1, 0), (1, Dv)).reshape(Dv)
            e0 = _decayed_estimate(raw0, kr, d0)
            e1 = _decayed_estimate(raw1, kr, d1)
            delta0 = _delta_from_decayed_estimate(e0, d0, v0, b0)
            delta1 = _delta_from_decayed_estimate(e1, d1, v1, b1)
            outer0 = _pair_outer(delta0, kr)
            outer1 = _pair_outer(delta1, kr)
            updated0 = _pair_update(raw0, d0, outer0)
            updated1 = _pair_update(raw1, d1, outer1)
            tl.store(sp0, updated0)
            if EMIT_FINAL_OUTPUT and hk + 1 == KPC:
                first_sp = tl.make_block_ptr(STATE_VK + (slot * Hv + core * VPC + h1) * Dv * Dk,
                    (64, Dk), (Dk, 1), (0, 0), (64, Dk), (1, 0))
                first_value = tl.zeus.sram_subview(updated1, (0, 0), (64, Dk))
                tl.store(first_sp, first_value)
                pending_state = tl.zeus.sram_subview(updated1, (64, 0), (64, Dk))
            else:
                tl.store(sp1, updated1)
            if hk + 1 < KPC:
                sn = tl.make_block_ptr(STATE_VK + (slot * Hv + core * VPC + h0 + 2) * Dv * Dk, (Dv, Dk), (Dk, 1), (0, 0), (Dv, Dk), (1, 0))
                prefetched_state = tl.load(sn)
            if DIRECT_TAP_CONV and SCALE_SCHEDULE == 0:
                raw_sum0 = _pair_output(updated0, qr, Dv, True, True)
                raw_sum1 = _pair_output(updated1, qr, Dv, True, True)
                if hk == 0:
                    held_sum0 = raw_sum0
                    held_sum1 = raw_sum1
                else:
                    held_out0 = ztl.vp_hint(held_sum0 * 128 ** (-0.5), num_vp=1).reshape(1, Dv)
                    held_out1 = ztl.vp_hint(held_sum1 * 128 ** (-0.5), num_vp=1).reshape(1, Dv)
                    out0 = ztl.vp_hint(raw_sum0 * 128 ** (-0.5), num_vp=1).reshape(1, Dv)
                    out1 = ztl.vp_hint(raw_sum1 * 128 ** (-0.5), num_vp=1).reshape(1, Dv)
                    local_outputs = _collect_head_output(local_outputs, held_out0, 0)
                    local_outputs = _collect_head_output(local_outputs, held_out1, 1)
                    local_outputs = _collect_head_output(local_outputs, out0, 2)
                    local_outputs = _collect_head_output(local_outputs, out1, 3)
            else:
                out0 = _pair_output(updated0, qr, Dv, True, False, HEAD_ROUND)
                out1 = _pair_output(updated1, qr, Dv, True, False, HEAD_ROUND)
                local_outputs = _collect_head_output(local_outputs, out0, hk * GROUP)
                local_outputs = _collect_head_output(local_outputs, out1, hk * GROUP + 1)
        op = tl.make_block_ptr(OUTPUT + core * VPC * Dv, (VPC, Dv), (Dv, 1), (0, 0), (VPC, Dv), (1, 0))
        if HEAD_ROUND:
            rounded = local_outputs
        else:
            rounded = ztl.vp_hint(local_outputs.to(tl.bfloat16), num_vp=1)
        if WRITE_RAW_RECURRENT:
            tl.store(tl.make_block_ptr(RAW_RECURRENT + core * VPC * Dv, (VPC, Dv), (Dv, 1), (0, 0), (VPC, Dv), (1, 0)), rounded)
        y = rounded.to(tl.float32)
        z = tl.load(tl.make_block_ptr(Z + core * VPC * Dv, (VPC, Dv), (Dv, 1), (0, 0), (VPC, Dv), (1, 0))).to(tl.float32)
        gamma = NORM_GAMMA
        ss = tl.sum(y * y, axis=1)
        rstd = tl.rsqrt(ss * (1.0 / Dv) + 1e-06)
        OUTPUT_VP: tl.constexpr = FINAL_LANES if FINAL_LANES > 0 else (4 if DIRECT_TAP_CONV else 1)
        gate = ztl.vp_hint(_silu(z, True), num_vp=1)
        # Use four lanes on the selected BS8 rows while State stores are in flight.
        normed = ztl.vp_hint(y * rstd[:, None], num_vp=NORM_VP)
        normed = ztl.vp_hint(normed * gamma[None, :], num_vp=NORM_VP)
        normed = ztl.vp_hint((normed * gate).to(tl.bfloat16), num_vp=OUTPUT_VP)
        tl.store(op, normed)
        if EMIT_FINAL_OUTPUT:
            tl.zeus.barrier()
            pending_base = STATE_VK + (slot * Hv + core * VPC + VPC - 1) * Dv * Dk + 64 * Dk
            _gdn_final_projection_with_state(Z - 1024, FINAL_WEIGHT, FINAL_OUT + 6 * 4096,
                                             pending_base, pending_state)
    else:
        empty = tl.make_block_ptr(OUTPUT + core * (Hv // CORE_NUM) * Dv, (Hv // CORE_NUM, Dv), (Dv, 1), (0, 0), (Hv // CORE_NUM, Dv), (1, 0))
        tl.store(empty, tl.zeros((Hv // CORE_NUM, Dv), tl.bfloat16))
        if WRITE_RAW_RECURRENT:
            rp = tl.make_block_ptr(RAW_RECURRENT + core * (Hv // CORE_NUM) * Dv, (Hv // CORE_NUM, Dv), (Dv, 1), (0, 0), (Hv // CORE_NUM, Dv), (1, 0))
            tl.store(rp, tl.zeros((Hv // CORE_NUM, Dv), tl.bfloat16))
    if LAST_ROW:
        tl.zeus.barrier()


# TP4 output projection

@triton.jit
def sgl_gdn_tp4_projection_only(ACTIVATION, WEIGHT_DESC, OUTPUT,
                                CORE_NUM: tl.constexpr,
                                PE_MAPPING: tl.constexpr = 0, BATCH: tl.constexpr=4):
    tl.static_assert(CORE_NUM == 2)
    core = tl.program_id(0)
    weight = tl.load(WEIGHT_DESC + core).to(tl.pointer_type(tl.bfloat16))
    activation = tl.load(tl.make_block_ptr(
        ACTIVATION, (BATCH, 1024), (1024, 1), (0, 0), (BATCH, 1024), (1, 0)))
    w = tl.load(tl.make_block_ptr(
        weight, (2048, 1024), (1024, 1), (0, 0), (2048, 1024), (1, 0)),
        memory_type='weight')
    if PE_MAPPING == 1:
        output = pe_dot(activation, tl.trans(w), 'KC', 1, 8, 16)
    elif PE_MAPPING == 2:
        output = pe_dot(activation, tl.trans(w), 'KC', 2, 4, 16)
    else:
        output = tl.dot(activation, tl.trans(w), out_dtype=tl.float32)
    tl.store(tl.make_block_ptr(OUTPUT, (BATCH, 4096), (4096, 1),
                               (0, core * 2048), (BATCH, 2048), (1, 0)),
             output.to(tl.bfloat16))


# Fused TP4 decode

@triton.jit
def _store_tp4_bs8_view(SOURCE, DEST, BEGIN: tl.constexpr, COLUMN: tl.constexpr, WIDTH: tl.constexpr, DEST_WIDTH: tl.constexpr, BLOCK_M: tl.constexpr):
    view = tl.zeus.sram_subview(SOURCE, (0, BEGIN), (BLOCK_M, WIDTH))
    tl.store(tl.make_block_ptr(DEST + COLUMN, (BLOCK_M, DEST_WIDTH), (DEST_WIDTH, 1), (0, 0), (BLOCK_M, WIDTH), (1, 0)), view)


@triton.jit
def _project_tp4_bs8_tile(hidden, wi, ROW: tl.constexpr, TILE: tl.constexpr):
    core = tl.program_id(0)
    weight = tl.load(wi + core).to(tl.pointer_type(tl.bfloat16))
    a = tl.load(tl.make_block_ptr(hidden + ROW * 4096, (TILE, 4096), (4096, 1), (0, 0), (TILE, 4096), (1, 0)))
    w = tl.load(tl.make_block_ptr(weight, (1664, 4096), (4096, 1), (0, 0), (1664, 4096), (1, 0)), memory_type='weight', boundary_check=(0,), padding_option='zero')
    return pe_dot(a, tl.trans(w), 'KC', 2, 4, 16)


@triton.jit
def _publish_tp4_bs8_tile(result, qkv_ptr, z_ptr, g_ptr, beta_ptr, dt, ae, BLOCK_M: tl.constexpr):
    PACKED_QKV: tl.constexpr = True
    core = tl.program_id(0)
    rounded = ztl.vp_hint(result.to(tl.bfloat16), num_vp=4 if BLOCK_M > 1 else 1)
    if core == 0:
        if PACKED_QKV:
            _store_tp4_bs8_view(rounded, qkv_ptr, 0, 0, 256, 2048, BLOCK_M=BLOCK_M)
            _store_tp4_bs8_view(rounded, qkv_ptr, 512, 256, 256, 2048, BLOCK_M=BLOCK_M)
            _store_tp4_bs8_view(rounded, qkv_ptr, 1024, 512, 512, 2048, BLOCK_M=BLOCK_M)
            _store_tp4_bs8_view(rounded, qkv_ptr, 256, 1024, 256, 2048, BLOCK_M=BLOCK_M)
            _store_tp4_bs8_view(rounded, qkv_ptr, 768, 1280, 256, 2048, BLOCK_M=BLOCK_M)
            _store_tp4_bs8_view(rounded, qkv_ptr, 1536, 1536, 128, 2048, BLOCK_M=BLOCK_M)
        else:
            _store_tp4_bs8_view(rounded, qkv_ptr, 0, 0, 1024, 2048, BLOCK_M=BLOCK_M)
            _store_tp4_bs8_view(rounded, qkv_ptr, 1024, 1024, 512, 2048, BLOCK_M=BLOCK_M)
            _store_tp4_bs8_view(rounded, qkv_ptr, 1536, 1536, 128, 2048, BLOCK_M=BLOCK_M)
    else:
        _store_tp4_bs8_view(rounded, qkv_ptr, 0, 1664, 384, 2048, BLOCK_M=BLOCK_M)
        _store_tp4_bs8_view(rounded, z_ptr, 384, 0, 1024, 1024, BLOCK_M=BLOCK_M)
        a = tl.zeus.sram_subview(result, (0, 1408), (BLOCK_M, 8))
        b = tl.zeus.sram_subview(result, (0, 1536), (BLOCK_M, 8))
        g = -ae[None, :] * tl.zeus.softplus(a + dt[None, :])
        beta = tl.zeus.sigmoid(b, approx='fast', seg_num=64)
        gp = tl.make_block_ptr(g_ptr, (BLOCK_M, 8), (8, 1), (0, 0), (BLOCK_M, 8), (1, 0))
        bp = tl.make_block_ptr(beta_ptr, (BLOCK_M, 8), (8, 1), (0, 0), (BLOCK_M, 8), (1, 0))
        tl.store(gp, g, boundary_check=(1,))
        tl.store(bp, beta, boundary_check=(1,))


@triton.jit
def _gdn_tp4_bs8_last_rows(qkv, conv_state, state, z, gamma, weights, recurrent,
                          qkv_tile, decays, betas, indices, next_history, lead_slot,
                          tail_slot, N_POOL: tl.constexpr, VALID_PAIR: tl.constexpr, FINAL_WEIGHT=0, FINAL_OUT=0):
    TILE: tl.constexpr = 2
    tile: tl.constexpr = 3
    core = tl.program_id(0)
    for local_row in tl.static_range(TILE):
        ready_qkv = tl.zeus.sram_subview(qkv_tile, (local_row * 8, 0), (8, 128))
        row = tile * TILE + local_row
        slot = lead_slot if local_row == 0 else tail_slot
        d = tl.zeus.sram_subview(decays, (local_row * 4,), (4,))
        b = tl.zeus.sram_subview(betas, (local_row * 4,), (4,))
        history = next_history
        sgl_gdn_tp4_tap_native_narrow_schedule(
            qkv + row * 2048, conv_state, state, z + row * 1024, z + row * 1024,
            gamma, slot, EPS=1e-06, POOL=N_POOL, Hk=4, Hv=8, Dk=128, Dv=128,
            CORE_NUM=2, DV_TILE=128, PREPARED_DECAYS=d, PREPARED_BETAS=b,
            QW0=weights, FIRST_ROW=local_row == 0, RAW_RECURRENT=recurrent + row * 1024,
            DIRECT_TAP_CONV=True, WRITE_RAW_RECURRENT=False,
            X_PRELOADED=ready_qkv, HAS_X_PRELOADED=tile > 0, HISTORY=history, NORM_VP=4 if tile >= 2 and local_row == 1 else 1, SCALE_SCHEDULE=1, HEAD_ROUND=True, FINAL_LANES=1,
            OUTER_HINT=True, VALID_PAIR=VALID_PAIR,
            EMIT_FINAL_OUTPUT=VALID_PAIR and local_row == 1, FINAL_WEIGHT=FINAL_WEIGHT, FINAL_OUT=FINAL_OUT,
        )
        if local_row == 0 or tile + 1 < 8 // TILE:
            # Each core owns its history slice. Load after the current row updates it.
            next_slot = tl.gather(indices, tl.full((1,), row + 1, tl.int32), 0).reshape(())
            safe_slot = tl.where(next_slot.to(tl.uint32) < N_POOL, next_slot, 0)
            next_base = conv_state + safe_slot * 6144 + core * 1024
            next_history = _load_tp4_bs8_conv_history(next_base)


@triton.jit
def _packed_gdn_tp4_bs8(hidden, wi, wo, dt, aexp, conv_weight, norm_weight, conv_state, state, indices_ptr, qkv, z, g, beta, recurrent, out, N_POOL: tl.constexpr):
    ztl.parallel_executor_hint()
    TILE: tl.constexpr = 2
    current = _project_tp4_bs8_tile(hidden, wi, 0, TILE)
    dt_value = tl.load(tl.make_block_ptr(dt, (8,), (1,), (0,), (8,), (0,)))
    aexp_value = tl.load(tl.make_block_ptr(aexp, (8,), (1,), (0,), (8,), (0,)))
    core = tl.program_id(0)
    # Prepare the VP norm operand while the first input projection is in flight.
    gamma = tl.load(tl.make_block_ptr(norm_weight, (128,), (1,), (0,), (128,), (0,))).to(tl.float32)
    indices = tl.load(tl.make_block_ptr(indices_ptr, (8,), (1,), (0,), (8,), (0,)))
    # Stage the first row's oldest tap while the input projection runs.
    first_slot = tl.gather(indices, tl.full((1,), 0, tl.int32), 0).reshape(())
    first_slot = tl.where(first_slot.to(tl.uint32) < N_POOL, first_slot, 0)
    base = conv_state + first_slot * 6144 + core * 1024
    first_h0 = tl.load(tl.make_block_ptr(base, (8, 128), (128, 1), (0, 0), (8, 128), (1, 0)))
    first_history = (first_h0,)
    _publish_tp4_bs8_tile(current, qkv, z, g, beta, dt_value, aexp_value, TILE)
    tl.zeus.barrier()
    weights = _load_tp4_bs8_conv_weights(conv_weight, core)
    for tile in tl.static_range(8 // TILE):
        gates = tl.load(tl.make_block_ptr(g + tile * TILE * 8 + core * 4, (TILE, 4), (8, 1), (0, 0), (TILE, 4), (1, 0))).reshape(TILE * 4)
        decays = tl.exp(gates)
        # Dispatch the next projection before loading beta for the first tile.
        if tile == 0:
            ahead = _project_tp4_bs8_tile(hidden, wi, (tile + 1) * TILE, TILE)
        betas = tl.load(tl.make_block_ptr(beta + tile * TILE * 8 + core * 4, (TILE, 4), (8, 1), (0, 0), (TILE, 4), (1, 0))).reshape(TILE * 4)
        if 0 < tile and tile + 1 < 8 // TILE:
            ahead = _project_tp4_bs8_tile(hidden, wi, (tile + 1) * TILE, TILE)
        if tile > 0:
            qkv_src = tl.make_block_ptr(qkv + tile * TILE * 2048 + core * 1024,
                                        (TILE, 1024), (2048, 1), (0, 0), (TILE, 1024), (1, 0))
            qkv_tile = tl.load(qkv_src).reshape(TILE * 8, 128)
        if tile == 3:
            # Publish both cores' gated rows 4–5 before their output PE reads them.
            # The PE runs while VP processes the last tile.
            tl.zeus.barrier()
            sgl_gdn_tp4_projection_only(z + 4 * 1024, wo, out + 4 * 4096,
                                         CORE_NUM=2, PE_MAPPING=0, BATCH=2)
        if tile == 3:
            lead_slot = tl.gather(indices, tl.full((1,), tile * TILE, tl.int32), 0).reshape(())
            tail_slot = tl.gather(indices, tl.full((1,), tile * TILE + 1, tl.int32), 0).reshape(())
            # Reuse one slot check across both rows so VP can issue across their boundary.
            if N_POOL <= 2147483647:
                pair_valid = (lead_slot.to(tl.uint32) < N_POOL) & (tail_slot.to(tl.uint32) < N_POOL)
            else:
                pair_valid = False
            if pair_valid:
                _gdn_tp4_bs8_last_rows(
                    qkv, conv_state, state, z, gamma, weights, recurrent,
                    qkv_tile, decays, betas, indices, next_history, lead_slot,
                    tail_slot, N_POOL, True, wo, out,
                )
            else:
                _gdn_tp4_bs8_last_rows(
                    qkv, conv_state, state, z, gamma, weights, recurrent,
                    qkv_tile, decays, betas, indices, next_history, lead_slot,
                    tail_slot, N_POOL, False,
                )
        else:
            for local_row in tl.static_range(TILE):
                if tile > 0:
                    ready_qkv = tl.zeus.sram_subview(qkv_tile, (local_row * 8, 0), (8, 128))
                else:
                    ready_qkv = 0
                row = tile * TILE + local_row
                slot = tl.gather(indices, tl.full((1,), row, tl.int32), 0).reshape(())
                d = tl.zeus.sram_subview(decays, (local_row * 4,), (4,))
                b = tl.zeus.sram_subview(betas, (local_row * 4,), (4,))
                history = next_history if local_row == 1 or tile > 0 else first_history
                sgl_gdn_tp4_tap_native_narrow_schedule(
                    qkv + row * 2048, conv_state, state, z + row * 1024, z + row * 1024,
                    gamma, slot, EPS=1e-06, POOL=N_POOL, Hk=4, Hv=8, Dk=128, Dv=128,
                    CORE_NUM=2, DV_TILE=128, PREPARED_DECAYS=d, PREPARED_BETAS=b,
                    QW0=weights, FIRST_ROW=local_row == 0, RAW_RECURRENT=recurrent + row * 1024,
                    DIRECT_TAP_CONV=True, WRITE_RAW_RECURRENT=False,
                    X_PRELOADED=ready_qkv, HAS_X_PRELOADED=tile > 0, HISTORY=history, NORM_VP=4 if tile >= 2 and local_row == 1 else 1, SCALE_SCHEDULE=1, HEAD_ROUND=True, FINAL_LANES=1, OUTER_HINT=True,
                )
                if local_row == 0 or tile + 1 < 8 // TILE:
                    # Each core owns its history slice. Load after the current row updates it.
                    next_slot = tl.gather(indices, tl.full((1,), row + 1, tl.int32), 0).reshape(())
                    safe_slot = tl.where(next_slot.to(tl.uint32) < N_POOL, next_slot, 0)
                    next_base = conv_state + safe_slot * 6144 + core * 1024
                    next_history = _load_tp4_bs8_conv_history(next_base)
                if local_row == 0 and tile + 1 < 8 // TILE:
                    # Both cores publish the next tile before the second row runs.
                    _publish_tp4_bs8_tile(ahead, qkv + (tile + 1) * TILE * 2048, z + (tile + 1) * TILE * 1024, g + (tile + 1) * TILE * 8, beta + (tile + 1) * TILE * 8, dt_value, aexp_value, TILE)
                    tl.zeus.barrier()
                    if tile == 2:
                        # The fence also publishes the first four rows for output PE.
                        sgl_gdn_tp4_projection_only(z, wo, out, CORE_NUM=2, PE_MAPPING=2, BATCH=4)
    if not pair_valid:
        tl.zeus.barrier()
        sgl_gdn_tp4_projection_only(z + 6 * 1024, wo, out + 6 * 4096,
                                     CORE_NUM=2, PE_MAPPING=0, BATCH=2)


@triton.jit
def _packed_gdn_tp4_small_batch(hidden, wi, wo, dt, aexp, conv_weight, norm_weight,
                                 conv_state, state, indices_ptr, qkv, z, g, beta,
                                 recurrent, out, N_POOL: tl.constexpr, BATCH: tl.constexpr):
    ztl.parallel_executor_hint()
    TILE: tl.constexpr = 1 if BATCH == 1 else 2
    TILES: tl.constexpr = BATCH // TILE
    INDEX_BLOCK: tl.constexpr = 8 if BATCH > 4 else BATCH
    core = tl.program_id(0)
    current = _project_tp4_bs8_tile(hidden, wi, 0, TILE)
    dt_value = tl.load(tl.make_block_ptr(dt, (8,), (1,), (0,), (8,), (0,)))
    ae_value = tl.load(tl.make_block_ptr(aexp, (8,), (1,), (0,), (8,), (0,)))
    gamma = tl.load(tl.make_block_ptr(norm_weight, (128,), (1,), (0,), (128,), (0,))).to(tl.float32)
    indices = tl.load(tl.make_block_ptr(indices_ptr, (BATCH,), (1,), (0,), (INDEX_BLOCK,), (0,)),
                      boundary_check=(0,), padding_option='zero')
    first_slot = tl.gather(indices, tl.full((1,), 0, tl.int32), 0).reshape(())
    first_slot = tl.where(first_slot.to(tl.uint32) < N_POOL, first_slot, 0)
    first_base = conv_state + first_slot * 6144 + core * 1024
    first_h0 = tl.load(tl.make_block_ptr(first_base, (8, 128), (128, 1), (0, 0), (8, 128), (1, 0)))
    first_history = (first_h0,)
    _publish_tp4_bs8_tile(current, qkv, z, g, beta, dt_value, ae_value, TILE)
    tl.zeus.barrier()
    weights = _load_tp4_bs8_conv_weights(conv_weight, core)
    for tile in tl.static_range(TILES):
        gate_values = tl.load(tl.make_block_ptr(g + tile * TILE * 8 + core * 4,
                                (TILE, 4), (8, 1), (0, 0), (TILE, 4), (1, 0))).reshape(TILE * 4)
        decays = tl.exp(gate_values)
        if tile + 1 < TILES:
            ahead = _project_tp4_bs8_tile(hidden, wi, (tile + 1) * TILE, TILE)
        betas = tl.load(tl.make_block_ptr(beta + tile * TILE * 8 + core * 4,
                                (TILE, 4), (8, 1), (0, 0), (TILE, 4), (1, 0))).reshape(TILE * 4)
        if tile > 0:
            tile_qkv = tl.load(tl.make_block_ptr(qkv + tile * TILE * 2048 + core * 1024,
                                (TILE, 1024), (2048, 1), (0, 0), (TILE, 1024), (1, 0))).reshape(TILE * 8, 128)
        for local_row in tl.static_range(TILE):
            row = tile * TILE + local_row
            slot = tl.gather(indices, tl.full((1,), row, tl.int32), 0).reshape(())
            d = tl.zeus.sram_subview(decays, (local_row * 4,), (4,))
            b = tl.zeus.sram_subview(betas, (local_row * 4,), (4,))
            if tile == 0 and local_row == 0:
                history = first_history
            else:
                history = next_history
            if tile > 0:
                row_qkv = tl.zeus.sram_subview(tile_qkv, (local_row * 8, 0), (8, 128))
            else:
                row_qkv = 0
            sgl_gdn_tp4_tap_native_narrow_schedule(
                qkv + row * 2048, conv_state, state, z + row * 1024, z + row * 1024,
                gamma, slot, EPS=1.e-6, POOL=N_POOL, Hk=4, Hv=8, Dk=128, Dv=128,
                CORE_NUM=2, DV_TILE=128, PREPARED_DECAYS=d, PREPARED_BETAS=b,
                QW0=weights, FIRST_ROW=local_row == 0, RAW_RECURRENT=recurrent + row * 1024,
                DIRECT_TAP_CONV=True, WRITE_RAW_RECURRENT=False,
                X_PRELOADED=row_qkv, HAS_X_PRELOADED=tile > 0, HISTORY=history,
                OUTER_HINT=True, NORM_VP=4 if BATCH == 6 and tile == 2 and local_row == 1 else 1,
            )
            if tile + 1 < TILES or local_row + 1 < TILE:
                next_slot = tl.gather(indices, tl.full((1,), row + 1, tl.int32), 0).reshape(())
                safe_slot = tl.where(next_slot.to(tl.uint32) < N_POOL, next_slot, 0)
                next_history = _load_tp4_bs8_conv_history(conv_state + safe_slot * 6144 + core * 1024)
            if local_row == 0 and tile + 1 < TILES:
                _publish_tp4_bs8_tile(ahead, qkv + (tile + 1) * TILE * 2048,
                    z + (tile + 1) * TILE * 1024, g + (tile + 1) * TILE * 8,
                    beta + (tile + 1) * TILE * 8, dt_value, ae_value, TILE)
                tl.zeus.barrier()
        tl.zeus.barrier()
        if BATCH == 6:
            if tile == 1:
                sgl_gdn_tp4_projection_only(z, wo, out, CORE_NUM=2, PE_MAPPING=2, BATCH=4)
            elif tile == 2:
                sgl_gdn_tp4_projection_only(z + 4096, wo, out + 16384, CORE_NUM=2, PE_MAPPING=0, BATCH=2)
        else:
            sgl_gdn_tp4_projection_only(z + tile * TILE * 1024, wo, out + tile * TILE * 4096,
                                          CORE_NUM=2, PE_MAPPING=0, BATCH=TILE)
    tl.zeus.barrier()


@triton.jit
def packed_gdn_tp4_same_abi(hidden, wi, wo, dt, aexp, conv_weight, norm_weight, conv_state, state, indices, qkv, z, g, beta, recurrent, out, N_POOL: tl.constexpr, BATCH: tl.constexpr = 4):
    if BATCH == 104:
        _packed_gdn_tp4_small_batch(hidden, wi, wo, dt, aexp, conv_weight, norm_weight,
            conv_state, state, indices, qkv, z, g, beta, recurrent, out, N_POOL, 4)
    elif BATCH == 1 or BATCH == 2 or BATCH == 6:
        _packed_gdn_tp4_small_batch(hidden, wi, wo, dt, aexp, conv_weight, norm_weight,
            conv_state, state, indices, qkv, z, g, beta, recurrent, out, N_POOL, BATCH)
    elif BATCH == 8:
        _packed_gdn_tp4_bs8(hidden, wi, wo, dt, aexp, conv_weight, norm_weight,
                           conv_state, state, indices, qkv, z, g, beta, recurrent, out, N_POOL)
    else:
        sgl_gdn_tp4_fullk_gate8_input(hidden, wi, qkv, z, g, beta, dt, aexp, 4, 4096, 2048, 1024, 8, 1664, 1024, CORE_NUM=2, BLOCK_M=4, BLOCK_N=128, BLOCK_K=4096, WEIGHT_ROW_ALIGN=64, H_STATIC=4096, RESIDENT_H4096=True, PROJECTION_TILES=8, PACKED_QKV=True, OUTPUT_TILE=1664)
        tl.zeus.barrier()
        packed_state_tp4(qkv, conv_weight, conv_state, state, indices, g, beta, z, norm_weight, recurrent, N_POOL)
        sgl_gdn_tp4_projection_only(z, wo, out, CORE_NUM=2, PE_MAPPING=2)

@triton.jit
def packed_state_tp4(X, WEIGHT, PLANES, STATE, INDEX, G, BETA, Z, NORM_WEIGHT, RECURRENT, POOL: tl.constexpr):
    core = tl.program_id(0)
    indices = tl.load(tl.make_block_ptr(INDEX, (4,), (1,), (0,), (4,), (0,)))
    weights = canonical_tp4_weights(WEIGHT, core)
    gamma = tl.load(tl.make_block_ptr(NORM_WEIGHT, (128,), (1,), (0,), (128,), (0,))).to(tl.float32)
    gates = tl.load(tl.make_block_ptr(G + core * 4, (4, 4), (8, 1), (0, 0), (4, 4), (1, 0))).reshape(16)
    decays = tl.exp(gates)
    betas = tl.load(tl.make_block_ptr(BETA + core * 4, (4, 4), (8, 1), (0, 0), (4, 4), (1, 0))).reshape(16)
    for row in tl.static_range(4):
        slot = tl.gather(indices, tl.full((1,), row, tl.int32), 0).reshape(())
        d = tl.zeus.sram_subview(decays, (row * 4,), (4,))
        b = tl.zeus.sram_subview(betas, (row * 4,), (4,))
        sgl_gdn_tp4_tap_native_narrow_schedule(X + row * 2048, PLANES, STATE, Z + row * 1024, Z + row * 1024, gamma, slot, EPS=1e-06, POOL=POOL, Hk=4, Hv=8, Dk=128, Dv=128, CORE_NUM=2, DV_TILE=128, PREPARED_DECAYS=d, PREPARED_BETAS=b, QW0=weights, FIRST_ROW=row == 0, LAST_ROW=row == 3, RAW_RECURRENT=RECURRENT + row * 1024)

@triton.jit
def packed_pre_norm_rows(hidden, weight, norm_out, EPS: tl.constexpr, OFFSET: tl.constexpr):
    offset = tl.program_id(0) * 8192
    xp = tl.make_block_ptr(hidden + offset, (2, 4096), (4096, 1), (0, 0), (2, 4096), (1, 0))
    wp = tl.make_block_ptr(weight, (1, 4096), (4096, 1), (0, 0), (1, 4096), (1, 0))
    yp = tl.make_block_ptr(norm_out + offset, (2, 4096), (4096, 1), (0, 0), (2, 4096), (1, 0))
    value = tl.load(xp).to(tl.float32)
    gamma = tl.load(wp).to(tl.float32) + OFFSET
    energy = tl.sum(value * value, axis=1, keep_dims=True)
    gained = value * gamma
    scale = tl.rsqrt(energy * (1.0 / 4096.0) + EPS)
    normalized = (gained * scale).to(tl.bfloat16)
    tl.store(yp, normalized)


# Native packed TP4 GDN through the unchanged model entry points.
#
# Every TP4 call executes the packed schedule. Existing tuning arguments remain
# in the signatures for caller compatibility and do not select a legacy kernel.
# State shapes/dtypes/bytes are unchanged; history uses shifted tap planes and
# recurrent state is FP32 VK. Canonical checkpoint conversion belongs at restore.

@triton.jit
def sglang_gdn_fused_tp4_kernel(hidden,wi,wo,dt,aexp,conv_weight,norm_weight,
    conv_state,state,indices,qkv,z,g,beta,recurrent,out,
    N_POOL: tl.constexpr,QKV_PC: tl.constexpr,Z_PC: tl.constexpr,
    DV_BLOCK: tl.constexpr,TUNED: tl.constexpr,PROJECTION_TILES: tl.constexpr,
    RESIDENT: tl.constexpr,CORE_NUM: tl.constexpr,
    SILU_MODE:tl.constexpr=1,TOKEN_OWNER:tl.constexpr=1,UNROLL:tl.constexpr=1,
    GROUPED_GATE_IO:tl.constexpr=0):
    # TP4's native state storage is packed; legacy tuning arguments are ABI-only.
    tl.static_assert(CORE_NUM == 2 and QKV_PC == 1664 and Z_PC == 1024)
    packed_gdn_tp4_same_abi(hidden, wi, wo, dt, aexp, conv_weight, norm_weight,
        conv_state, state, indices, qkv, z, g, beta, recurrent, out,
        N_POOL, 104 if GROUPED_GATE_IO == 104 else (GROUPED_GATE_IO - 100 if GROUPED_GATE_IO == 101 or GROUPED_GATE_IO == 102 or GROUPED_GATE_IO == 106 else (8 if GROUPED_GATE_IO == 8 else 4)))


def gdn_fused_tp4(hidden,input_weight,output_weight,conv_weight,norm_weight,
                  conv_state,state,indices,*,out=None,enable_jit=True,
                  dv_block=128,tuned=True,projection_tiles=2,resident=True,
                  pre_norm_weight=None,residual=None,norm_out=None,norm_eps=1e-6,
                  norm_weight_offset=1.0,norm_strategy="streamed",
                  silu_mode=None,token_owner=None,unroll=None,grouped_gate_io=None):
    """Run packed TP4 GDN for BS1/2/4/6/8; invalid slots emit zero rows.

    Batch is selected from hidden.shape and retains the existing JIT name/ABI.
    Its bank-padding compile policy is scoped to this launch. Pre-Norm fusion
    retains its qualified BS4 contract.

    History is tap-major with per-core Q/K/V channels and state is FP32 VK.
    Zero-filled tensors have the original shapes and can initialize a new pool.
    Restore canonical checkpoints using prepare_gdn_tp4_state before Decode.
    Legacy tuning arguments remain accepted; all calls use the packed schedule.
    Repeated slots update in token order. Inputs/output must be disjoint.
    """
    if tuple(hidden.shape) not in ((1,4096),(2,4096),(4,4096),(6,4096),(8,4096)) or hidden.dtype!=torch.bfloat16 or not hidden.is_contiguous():
        raise ValueError('hidden must be contiguous BF16 [1,2,4,6 or 8,4096]')
    batch = int(hidden.shape[0])
    if batch != 4 and pre_norm_weight is not None:
        raise ValueError('pre-Norm fusion is qualified only for BS4')
    if (getattr(input_weight,'_gdn_in_meta',None) or ())[:5]!=(2048,1024,8,128,4096):
        raise ValueError('input_weight must use the TP4 balanced GDN pack')
    if getattr(input_weight,'_gdn_in_layout',None)!='balanced':
        raise ValueError('input_weight must use balanced layout')
    if getattr(output_weight,'_rsgop_meta',None)!=(4096,1024,8,128,2048):
        raise ValueError('output_weight must use the TP4 gated O pack')
    if (conv_state.ndim!=3 or tuple(conv_state.shape[1:])!=(2048,3)
            or conv_state.dtype!=torch.bfloat16 or not conv_state.is_contiguous()
            or tuple(state.shape)!=(conv_state.shape[0],8,128,128)
            or state.dtype!=torch.float32 or not state.is_contiguous()):
        raise ValueError('conv BF16 [pool,2048,3] and state FP32 [pool,8,128,128] required')
    if tuple(conv_weight.shape)!=(2048,4) or conv_weight.dtype!=torch.bfloat16 or not conv_weight.is_contiguous():
        raise ValueError('conv_weight must be contiguous BF16 [2048,4]')
    if tuple(norm_weight.shape)!=(128,) or norm_weight.dtype!=torch.bfloat16 or not norm_weight.is_contiguous():
        raise ValueError('norm_weight must be contiguous BF16 [128]')
    if tuple(indices.shape)!=(batch,) or indices.dtype!=torch.int32 or not indices.is_contiguous():
        raise ValueError('indices must be contiguous int32 [batch]')
    if pre_norm_weight is None and (residual is not None or norm_out is not None):
        raise ValueError('pre_norm_weight is required with residual/norm_out')
    if dv_block not in (64,128) or projection_tiles not in (2,4):
        raise ValueError('unsupported DV/projection tile')
    # Paired markers detect mixed owners. They never select the implementation;
    # zero-initialized native TP4 tensors can be used directly without markers.
    uses_packed_tp4(conv_state, state)
    if silu_mode is None:silu_mode=1
    if token_owner is None:token_owner=True
    if unroll is None:unroll=True
    if grouped_gate_io is None:grouped_gate_io=pre_norm_weight is None
    for tensor in (input_weight,output_weight,conv_weight,norm_weight,conv_state,state,indices):
        if tensor.device!=hidden.device:raise ValueError('all inputs must share hidden.device')
    if out is None:out=torch.empty_like(hidden)
    if out.shape!=hidden.shape or out.dtype!=hidden.dtype or not out.is_contiguous() or out.device!=hidden.device:
        raise ValueError('out must be contiguous BF16 [batch,4096] on hidden.device')
    begin, end = out.data_ptr(), out.data_ptr() + out.numel() * out.element_size()
    for value in (hidden, conv_state, state, indices, conv_weight, norm_weight):
        start = value.data_ptr()
        if begin < start + value.numel() * value.element_size() and start < end:
            raise ValueError('out must not overlap packed TP4 inputs or state')
    for weight in (input_weight, output_weight):
        if (weight.dtype != torch.bfloat16
                or not torch.zeus.local_memory.is_local_mem_tensor(weight)
                or getattr(weight, '_zeus_core_num', 2) != 2):
            raise ValueError('TP4 projections require two-core packed BF16 weights')
    if state.shape[0] <= 0:
        raise ValueError('GDN state pool must contain at least one slot')
    dt,aexp=_gate_dev_buffers(input_weight,*input_weight._gdn_in_gate,8,hidden.device)
    qkv=torch.empty((batch,2048),dtype=hidden.dtype,device=hidden.device)
    z=torch.empty((batch,1024),dtype=hidden.dtype,device=hidden.device)
    g=torch.empty((batch,8),dtype=torch.float32,device=hidden.device)
    beta=torch.empty_like(g)
    recurrent=torch.empty((batch,8,128),dtype=hidden.dtype,device=hidden.device)
    qkv_pc,_,z_pc=input_weight._gdn_in_balanced_layout
    launch_options = {}
    if batch != 4 or pre_norm_weight is None:
        conv_weight = _prepare_tp4_bs8_conv_weight(conv_weight)
        flags = os.environ.get('ZEUS_COMPILER_EXTRA_FLAGS', '')
        for option in (
            '--preserve-vp-out-of-place',
            '--inject-sync-verify-vp-out-of-place',
            '--avoid-vp-inflight-reuse',
            '--inject-sync-verify-reference-model',
        ):
            if option not in flags.split():
                flags += ' ' + option
        launch_options['zeus_compiler_extra_flags'] = (
            flags + ' --enable-bank-conflict-padding --incremental-inflight-replay=all')
    if pre_norm_weight is not None:
        validate_pre_norm(hidden,pre_norm_weight,residual,norm_out,
            eps=norm_eps,weight_offset=norm_weight_offset,
            strategy="resident" if norm_strategy=="streamed" else norm_strategy)
        if norm_strategy != "streamed":
            raise ValueError("GDN pre-Norm supports norm_strategy=streamed; resident variants regress Parallel Executor")
        normalized_scratch=torch.empty_like(hidden) if norm_strategy=="streamed" and norm_out is None else norm_out
        sglang_norm_gdn_fused_tp4_kernel[(2,)](hidden,residual if residual is not None else hidden,
            pre_norm_weight,normalized_scratch if normalized_scratch is not None else hidden,
            input_weight,output_weight,dt,aexp,conv_weight,norm_weight,conv_state,state,indices,
            qkv,z,g,beta,recurrent,out,N_POOL=int(state.shape[0]),QKV_PC=qkv_pc,Z_PC=z_pc,
            EPS=float(norm_eps),OFFSET=float(norm_weight_offset),ADD=int(residual is not None),
            CORE_NUM=2,
            SILU_MODE=silu_mode,TOKEN_OWNER=int(bool(token_owner)),UNROLL=int(bool(unroll)),
            zeus_enable_jit=enable_jit,zeus_strict=True)
        return out
    # Preserve tags 0/1 for the BS4 pre-Norm path and 8 for BS8.
    # Tags 101/102/104/106 select the direct packed batch schedules.
    sglang_gdn_fused_tp4_kernel[(2,)](hidden,input_weight,output_weight,dt,aexp,
        conv_weight,norm_weight,conv_state,state,indices,qkv,z,g,beta,recurrent,out,
        N_POOL=int(state.shape[0]),QKV_PC=qkv_pc,Z_PC=z_pc,
        DV_BLOCK=dv_block,TUNED=int(bool(tuned)),PROJECTION_TILES=projection_tiles,RESIDENT=int(bool(resident)),CORE_NUM=2,
        SILU_MODE=silu_mode,TOKEN_OWNER=int(bool(token_owner)),UNROLL=int(bool(unroll)),
        GROUPED_GATE_IO=100 + batch if batch in (1,2,4,6) else 8,
        **launch_options,
        zeus_enable_jit=enable_jit,zeus_strict=True)
    return out


@triton.jit
def sglang_norm_gdn_fused_tp4_kernel(hidden,residual,pre_weight,norm_out,
    wi,wo,dt,aexp,conv_weight,norm_weight,conv_state,state,indices,
    qkv,z,g,beta,recurrent,out,N_POOL:tl.constexpr,QKV_PC:tl.constexpr,Z_PC:tl.constexpr,
    EPS:tl.constexpr,OFFSET:tl.constexpr,ADD:tl.constexpr,CORE_NUM:tl.constexpr,
    SILU_MODE:tl.constexpr=1,TOKEN_OWNER:tl.constexpr=1,UNROLL:tl.constexpr=1):
    # Bounded Norm workspace preserves Parallel Executor for the recurrence.
    # Full resident A was measured with the parallel hint rejected.
    ztl.parallel_executor_hint()
    if not ADD:
        packed_pre_norm_rows(hidden,pre_weight,norm_out,EPS,OFFSET)
    else:
        pre_norm_write_tp4(hidden,residual,pre_weight,norm_out,EPS,OFFSET,ADD)
    tl.zeus.barrier()
    sglang_gdn_fused_tp4_kernel(norm_out,wi,wo,dt,aexp,conv_weight,norm_weight,
        conv_state,state,indices,qkv,z,g,beta,recurrent,out,
        N_POOL,QKV_PC,Z_PC,128,True,2,True,CORE_NUM,
        SILU_MODE,TOKEN_OWNER,UNROLL)
