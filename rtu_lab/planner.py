"""FC03 读请求合并规划。

规则：
- 清零命令（FC06）把读请求分成两侧，帧不允许跨越清零点；
- 同一条原始请求必须被清零同侧的一帧**完整覆盖**（帧可顺带读取请求之间的
  中间地址，也可覆盖被长请求包住的短请求）；
- 一帧最多读 16 个寄存器（合并后所有请求的并集跨度 ≤ 16）；
- 在“帧数上限 + 收发总字节上限”同时满足的方案中选帧数最少者，帧数相同再选
  字节最少者；无解时整批不发并给出诊断。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import modbus

READ_TX = 8                       # FC03 请求固定 8 字节
WRITE_TX = WRITE_RX = 8           # FC06 请求/回执各 8 字节
CLEAR_BYTES = WRITE_TX + WRITE_RX


@dataclass
class ReadRequest:
    index: int          # 网页上的原始序号（0 起）
    start: int
    qty: int

    @property
    def end(self) -> int:
        return self.start + self.qty


@dataclass
class ReadFrame:
    start: int
    qty: int
    covers: list[int] = field(default_factory=list)
    tx_bytes: int = READ_TX

    @property
    def rx_bytes(self) -> int:
        return 3 + 2 * self.qty + 2  # 站号+功能码+字节数 + 数据 + CRC

    @property
    def total_bytes(self) -> int:
        return self.tx_bytes + self.rx_bytes


def validate_requests(rows: list[dict]) -> tuple[list[ReadRequest] | None, str | None]:
    """校验网页输入，返回规范化请求列表（最多 12 条，地址 0..63，数量 1..16）。"""
    if not rows:
        return None, "至少需要一条 FC03 读请求"
    if len(rows) > modbus.MAX_REQUESTS:
        return None, f"读请求最多 {modbus.MAX_REQUESTS} 条，当前 {len(rows)} 条"

    reqs: list[ReadRequest] = []
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            return None, f"第 {i + 1} 条请求格式错误"
        try:
            start = int(row.get("start"))
            qty = int(row.get("qty"))
        except (TypeError, ValueError):
            return None, f"第 {i + 1} 条请求的起始地址或数量缺失/不是整数"
        if not 0 <= start < modbus.REGISTER_COUNT:
            return None, f"第 {i + 1} 条请求起始地址 {start} 越界（0..{modbus.REGISTER_COUNT - 1}）"
        if not 1 <= qty <= modbus.MAX_READ_QTY:
            return None, f"第 {i + 1} 条请求数量 {qty} 越界（1..{modbus.MAX_READ_QTY}）"
        if start + qty > modbus.REGISTER_COUNT:
            return None, f"第 {i + 1} 条请求结束地址 {start + qty} 超出读数区（共 {modbus.REGISTER_COUNT} 个寄存器）"
        reqs.append(ReadRequest(index=i, start=start, qty=qty))
    return reqs, None


def _mask_span(reqs: list[ReadRequest], mask: int) -> int:
    """一组请求（位掩码）的并集跨度：末址+1 − 首址。"""
    first = last = None
    for i, r in enumerate(reqs):
        if mask >> i & 1:
            if first is None or r.start < first:
                first = r.start
            if last is None or r.end > last:
                last = r.end
    return 0 if first is None else last - first


def _solve_side(reqs: list[ReadRequest]) -> dict[int, tuple[int, list[ReadFrame]]]:
    """枚举一侧的全部合法分帧方式。

    返回 {帧数: (该帧数下最少读取的寄存器总数, 对应帧列表)}。
    只需保留每个帧数下的最小寄存器数——总字节中除了每帧固定的 13 字节，
    其余只与读取的寄存器总数成正比。
    """
    n = len(reqs)
    if n == 0:
        return {0: (0, [])}

    full = (1 << n) - 1

    # span[mask] / members[mask] 预先算好，避免重复遍历请求
    span = [0] * (1 << n)
    members: list[list[int]] = [[] for _ in range(1 << n)]
    for mask in range(1, 1 << n):
        low = mask & -mask
        bit = low.bit_length() - 1
        rest = mask ^ low
        members[mask] = members[rest] + [bit]
        span[mask] = _mask_span(reqs, mask)

    # best[mask]: {帧数: (寄存器数, 选中子集)}，子集必须包含 mask 的最低位，
    # 避免同一分组被重复枚举。
    best: dict[int, dict[int, tuple[int, int]]] = {}

    def solve(mask: int) -> dict[int, tuple[int, int]]:
        if mask in best:
            return best[mask]
        if mask == 0:
            best[mask] = {0: (0, 0)}
            return best[mask]
        low = mask & -mask
        result: dict[int, tuple[int, int]] = {}
        sub = mask
        while sub:
            if sub & low and span[sub] <= modbus.MAX_READ_QTY:
                for frames, (regs, _) in solve(mask ^ sub).items():
                    candidate = (regs + span[sub], sub)
                    current = result.get(frames + 1)
                    if current is None or candidate[0] < current[0]:
                        result[frames + 1] = candidate
            sub = (sub - 1) & mask
        best[mask] = result
        return result

    options = solve(full)
    output: dict[int, tuple[int, list[ReadFrame]]] = {}
    for frame_count, (regs, _) in options.items():
        frames: list[ReadFrame] = []
        mask, remain = full, frame_count
        while mask:
            sub = best[mask][remain][1]
            group = sorted(members[sub])
            starts = [reqs[i].start for i in group]
            ends = [reqs[i].end for i in group]
            frame = ReadFrame(
                start=min(starts),
                qty=max(ends) - min(starts),
                covers=sorted(reqs[i].index for i in group),
            )
            # 后置校验：帧必须完整包住组内每一条原始请求
            for i in group:
                r = reqs[i]
                if not (frame.start <= r.start and r.end <= frame.start + frame.qty):
                    raise AssertionError("分帧未完整覆盖原始请求")
            frames.append(frame)
            mask ^= sub
            remain -= 1
        frames.sort(key=lambda f: (f.start, f.qty))
        output[frame_count] = (regs, frames)
    return output


def _candidate(pre: tuple[int, list[ReadFrame]],
               post: tuple[int, list[ReadFrame]],
               include_clear: bool) -> dict:
    pre_count, pre_frames = pre
    post_count, post_frames = post
    read_count = pre_count + post_count
    frame_count = read_count + (1 if include_clear else 0)
    regs = sum(f.qty for f in pre_frames) + sum(f.qty for f in post_frames)

    frames: list[dict] = []
    for f in pre_frames:
        frames.append({"kind": "read", "start": f.start, "qty": f.qty,
                       "covers": list(f.covers),
                       "tx_bytes": f.tx_bytes, "rx_bytes": f.rx_bytes})
    if include_clear:
        frames.append({"kind": "clear",
                       "address": modbus.CLEAR_REGISTER, "value": 0,
                       "covers": [],
                       "tx_bytes": WRITE_TX, "rx_bytes": WRITE_RX})
    for f in post_frames:
        frames.append({"kind": "read", "start": f.start, "qty": f.qty,
                       "covers": list(f.covers),
                       "tx_bytes": f.tx_bytes, "rx_bytes": f.rx_bytes})

    tx = sum(f["tx_bytes"] for f in frames)
    rx = sum(f["rx_bytes"] for f in frames)
    return {
        "frames": frames,
        "request_frame_count": frame_count,
        "tx_bytes": tx,
        "rx_bytes": rx,
        "total_bytes": tx + rx,
        "read_registers": regs,
        "pre_frame_count": pre_count,
        "post_frame_count": post_count,
    }


def _best_effort(candidate: dict) -> dict:
    return {
        "request_frame_count": candidate["request_frame_count"],
        "tx_bytes": candidate["tx_bytes"],
        "rx_bytes": candidate["rx_bytes"],
        "total_bytes": candidate["total_bytes"],
    }


def plan_batch(
    rows: list[dict],
    clear_position: int,
    include_clear: bool,
    max_frames: int,
    max_bytes: int,
) -> dict:
    """规划整批报文，返回可行方案或无解原因。"""
    try:
        clear_position = int(clear_position)
        max_frames = int(max_frames)
        max_bytes = int(max_bytes)
    except (TypeError, ValueError):
        return {"feasible": False,
                "reason": "清零位置、帧数上限、字节上限必须为整数",
                "frames": []}
    reqs, error = validate_requests(rows)
    if error:
        return {"feasible": False, "reason": error, "frames": []}

    n = len(reqs)
    if include_clear and not 0 <= clear_position <= n:
        return {"feasible": False,
                "reason": f"清零位置 {clear_position} 非法，应在 0..{n} 之间",
                "frames": []}
    if max_frames < 1 or max_bytes < 1:
        return {"feasible": False, "reason": "帧数上限和字节上限必须为正整数", "frames": []}

    pre = [r for r in reqs if r.index < clear_position] if include_clear else list(reqs)
    post = [r for r in reqs if r.index >= clear_position] if include_clear else []

    pre_options = _solve_side(pre)
    post_options = _solve_side(post)

    candidates = [
        _candidate((pre_count, pre_frames), (post_count, post_frames), include_clear)
        for pre_count, (_, pre_frames) in sorted(pre_options.items())
        for post_count, (_, post_frames) in sorted(post_options.items())
    ]
    candidates.sort(key=lambda c: (c["request_frame_count"],
                                   c["total_bytes"], c["tx_bytes"]))

    # 同时满足两个限额的方案里，帧数最少优先，其次字节最少
    feasible = [c for c in candidates
                if c["request_frame_count"] <= max_frames
                and c["total_bytes"] <= max_bytes]
    if feasible:
        chosen = feasible[0]
        chosen["feasible"] = True
        chosen["reason"] = None
        chosen["max_frames"] = max_frames
        chosen["max_bytes"] = max_bytes
        return chosen

    min_frames = candidates[0]["request_frame_count"]
    if min_frames > max_frames:
        # 帧数不够：优先提示理论最低帧数
        attempt = candidates[0]
        reason = (f"最少也需要 {min_frames} 个请求帧（上限 {max_frames}），"
                  f"整批不发")
    else:
        # 帧数够但字节超限：提示帧数上限内最少的收发字节
        within_frames = [c for c in candidates
                         if c["request_frame_count"] <= max_frames]
        attempt = min(within_frames,
                      key=lambda c: (c["total_bytes"],
                                     c["request_frame_count"], c["tx_bytes"]))
        reason = (f"在帧数上限 {max_frames} 内最少需收发 "
                  f"{attempt['total_bytes']} 字节（上限 {max_bytes}），整批不发")

    return {
        "feasible": False,
        "reason": reason,
        "best_effort": _best_effort(attempt),
        "best_effort_frames": attempt["frames"],
        "frames": [],
        "max_frames": max_frames,
        "max_bytes": max_bytes,
    }
