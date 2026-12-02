# coding: utf-8
"""客户端端到端 deadline 预算。

统一使用单调钟 ``time.monotonic()``：墙钟（``time.time()``）会被校时/NTP
回拨或跳变，只适合作为业务时间戳（时延展示、服务端 time_start 对齐），
不能用来计算“还剩多少秒”。

预算分层（互不复用）：
- CONNECT_DEADLINE：建立连接/握手
- FRAME_SEND_DEADLINE：单帧上传
- MIC_TERMINAL_DEADLINE：桌面 mic 松手 → 终态（含排队 + 推理）
- FILE_STALL_DEADLINE：文件上传/解码停滞
- FILE_RECEIPT_DEADLINE：文件回执停滞
"""

from __future__ import annotations

import asyncio
import time
from typing import Awaitable, Callable, Optional


# 建立连接/握手预算（秒）
CONNECT_DEADLINE = 5.0
# 单帧上传预算（秒）
FRAME_SEND_DEADLINE = 3.0
# 桌面 mic 松手 → 终态预算（秒，含排队 + 推理）
MIC_TERMINAL_DEADLINE = 30.0
# 文件上传/解码停滞预算（秒）
FILE_STALL_DEADLINE = 15.0
# 文件回执停滞预算（秒）
FILE_RECEIPT_DEADLINE = 60.0

# 等待终态时的轮询间隔（秒）
TERMINAL_POLL_INTERVAL = 0.05


class DeadlineExceeded(TimeoutError):
    """单调钟预算耗尽。"""


def now() -> float:
    """deadline 专用时钟：单调钟，不受墙钟校时影响。"""
    return time.monotonic()


class Deadline:
    """从创建时刻起算的单调钟预算。"""

    __slots__ = ('seconds', 'expires_at')

    def __init__(self, seconds: float):
        self.seconds = float(seconds)
        self.expires_at = now() + self.seconds

    def remaining(self) -> float:
        """剩余预算（秒），耗尽后恒为 0。"""
        return max(0.0, self.expires_at - now())

    def expired(self) -> bool:
        """预算是否已耗尽。"""
        return self.remaining() <= 0.0


async def run_within(awaitable, seconds: float):
    """在单调钟预算内等待 awaitable；耗尽抛 DeadlineExceeded。"""
    budget = Deadline(seconds)
    if budget.expired():
        if asyncio.iscoroutine(awaitable):
            awaitable.close()
        raise DeadlineExceeded(f'deadline exceeded: {seconds}s')
    try:
        return await asyncio.wait_for(awaitable, timeout=budget.remaining())
    except asyncio.TimeoutError as exc:
        raise DeadlineExceeded(f'deadline exceeded: {seconds}s') from exc


async def await_terminal(state, task_id: str, generation: int,
                         seconds: Optional[float] = None,
                         sleep: Optional[Callable[[float], Awaitable[None]]] = None,
                         poll: Optional[float] = None) -> str:
    """等待一次录音尝试的终态，超时立即在本地终结。

    返回：
        'ok'      终态已被消费（final tombstone 存在）
        'dropped' 尝试已被取消/断线/发送失败提前终结
        'timeout' 预算耗尽，本次调用刚终结该尝试
    """
    if seconds is None:
        seconds = MIC_TERMINAL_DEADLINE
    sleep = asyncio.sleep if sleep is None else sleep
    poll = TERMINAL_POLL_INTERVAL if poll is None else poll

    budget = Deadline(seconds)
    while True:
        if (task_id, generation) in state.final_tombstones:
            return 'ok'
        if not state.owns_task(task_id, generation):
            return 'dropped'
        remaining = budget.remaining()
        if remaining <= 0.0:
            state.finalize_attempt(task_id, 'timeout')
            return 'timeout'
        await sleep(min(poll, remaining))
