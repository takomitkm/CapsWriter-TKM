# coding: utf-8
"""
客户端状态管理模块

提供 ClientState 类用于管理客户端的全局状态。
使用 dataclass 提供类型安全和清晰的状态定义。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Optional, Dict, Any

if TYPE_CHECKING:
    import sounddevice as sd
    from websockets.legacy.client import WebSocketClientProtocol
    from .app import CapsWriterClient

from rich.console import Console
from rich.theme import Theme

from . import logger


# 配置 Rich console
_theme = Theme({
    'markdown.code': 'cyan',
    'markdown.item.number': 'yellow'
})
console = Console(highlight=False, soft_wrap=True, theme=_theme)

# 终结尝试记录上限（长跑进程不无限增长）
_ATTEMPT_OUTCOME_LIMIT = 256


@dataclass
class ClientState:
    """
    客户端运行状态

    管理客户端运行过程中的所有共享状态，包括事件循环、消息队列、
    WebSocket 连接、音频流和录音状态等。

    Attributes:
        loop: asyncio 事件循环
        queue_in: 音频数据输入队列
        queue_out: 处理结果输出队列（保留）
        websocket: WebSocket 客户端连接
        stream: 音频输入流
        recording: 是否正在录音
        recording_start_time: 录音开始时间戳
        audio_files: 任务ID到音频文件路径的映射
        last_recognition_text: 最近一次识别的最终文本（热词替换后），供"添加纠错记录"使用
    """

    queue_in: asyncio.Queue = field(default_factory=asyncio.Queue)
    queue_out: asyncio.Queue = field(default_factory=asyncio.Queue)
    websocket: Optional[WebSocketClientProtocol] = None
    stream: Optional[sd.InputStream] = None
    app: Optional[CapsWriterClient] = None

    recording: bool = False
    recording_start_time: float = 0.0
    audio_files: Dict[str, Path] = field(default_factory=dict)

    # 最近一次识别结果（用于手动添加纠错记录）
    last_recognition_text: Optional[str] = None

    # 最近一次输出内容（如果是 LLM 润色，则是润色结果；否则是原始识别结果）
    last_output_text: Optional[str] = None

    # 终态所有权：task_id -> (generation, window_id, connection_generation)。
    # 在 ShortcutTask.launch 注册，ResultProcessor 消费 final 前校验；
    # 迟到/串窗/旧连接结果一律不交付。
    pending_tasks: Dict[str, tuple] = field(default_factory=dict)
    # 已消费的终态集合：(task_id, generation)，有限期限 tombstone，防重复交付
    final_tombstones: set = field(default_factory=set)
    # 连接代次：每建立一条新连接递增。旧连接上未完成的尝试一律作废，
    # 新连接不接续旧段，旧连接迟到结果不能影响新任务。
    connection_generation: int = 0
    # 已终结尝试（取消/超时/断线/发送失败）的终态记录，task_id -> 原因。
    # 同时作为 tombstone：被终结的 task_id 不允许再次注册。
    attempt_outcomes: Dict[str, str] = field(default_factory=dict)

    def register_pending(self, task_id: str, generation: int, window_id: str = '') -> bool:
        """注册一次录音尝试的所有权（会话代次 + 目标窗口 + 连接代次）。

        Returns:
            True = 注册成功；False = 该 task_id 已被终结，拒绝复活。
        """
        if task_id in self.attempt_outcomes:
            return False
        # 重复登记（launch 预登记 + recorder 自登记）必须沿用首次登记时的
        # 连接代次，否则中途重连会把旧尝试“挂”到新连接上（等于接续旧段）。
        existing = self.pending_tasks.get(task_id)
        if existing is not None and len(existing) > 2:
            connection_generation = existing[2]
        else:
            connection_generation = self.connection_generation
        # 二次登记（launch 预登记后有 recorder 自登记）不带窗口时，
        # 必须沿用首次捕获的窗口签名，否则会被覆盖成空、复核失效。
        if not window_id and existing is not None and len(existing) > 1:
            window_id = existing[1] or ''
        self.pending_tasks[task_id] = (generation, window_id, connection_generation)
        self.final_tombstones = {
            t for t in self.final_tombstones if t[0] != task_id
        }
        return True

    def owns_task(self, task_id: str, generation: int) -> bool:
        """该 task_id 当前代次是否归本客户端（且属于当前连接）所有。"""
        entry = self.pending_tasks.get(task_id)
        if entry is None or entry[0] != generation:
            return False
        # 兼容旧式两元组 pending（外部直接塞入的测试/旧数据）
        conn_generation = entry[2] if len(entry) > 2 else self.connection_generation
        return conn_generation == self.connection_generation

    def finalize_attempt(self, task_id: Optional[str], outcome: str) -> bool:
        """立即终结本地尝试：撤销所有权并记录原因，迟到结果不再可能交付。

        Returns:
            True = 该 task_id 之前确实有未完成的所有权。
        """
        if not task_id:
            return False
        existed = self.pending_tasks.pop(task_id, None) is not None
        self.attempt_outcomes[task_id] = outcome
        # 长跑进程里不无限增长：只保留最近一批终结记录
        while len(self.attempt_outcomes) > _ATTEMPT_OUTCOME_LIMIT:
            self.attempt_outcomes.pop(next(iter(self.attempt_outcomes)))
        return existed

    def invalidate_attempts(self, outcome: str) -> int:
        """作废当前所有未完成尝试（断线/退出），返回受影响的尝试数。"""
        count = 0
        for task_id in list(self.pending_tasks):
            if self.finalize_attempt(task_id, outcome):
                count += 1
        return count

    def begin_connection(self) -> int:
        """建立新连接：连接代次递增，并作废旧连接上所有未完成尝试。"""
        self.connection_generation += 1
        self.invalidate_attempts('disconnected')
        return self.connection_generation

    def consume_final(self, task_id: str, generation: int) -> bool:
        """尝试消费终态：仅持有所有权且未消费过时成功（at-most-once）。"""
        if not self.owns_task(task_id, generation):
            return False
        key = (task_id, generation)
        if key in self.final_tombstones:
            return False
        self.final_tombstones.add(key)
        return True

    def drop_pending(self, task_id: str) -> None:
        """任务终结/取消后移除 pending，避免迟到结果被当新任务。"""
        self.pending_tasks.pop(task_id, None)



    def reset(self) -> None:
        """
        重置状态

        清理所有状态，关闭连接和流。用于重新初始化或退出时清理。
        """
        logger.debug("正在重置客户端状态...")

        # 关闭 WebSocket 连接
        ws = self.websocket
        if ws is not None:
            try:
                if not ws.closed and self.app and self.app.loop and self.app.loop.is_running():
                    asyncio.run_coroutine_threadsafe(ws.close(), self.app.loop)
            except Exception:
                pass
            self.websocket = None

        # 关闭音频流
        if self.stream is not None:
            try:
                self.stream.close()
                logger.debug("音频流已关闭")
            except Exception:
                pass
            self.stream = None

        # 重置其他状态
        self.recording = False
        self.recording_start_time = 0.0
        self.audio_files.clear()
        self.pending_tasks.clear()
        self.final_tombstones.clear()
        self.attempt_outcomes.clear()
        self.connection_generation = 0

        logger.debug("客户端状态重置完成")

    def start_recording(self, start_time: float) -> None:
        """
        开始录音

        Args:
            start_time: 录音开始的时间戳
        """
        self.recording = True
        self.recording_start_time = start_time
        logger.debug(f"录音状态已更新: recording=True, start_time={start_time:.2f}")

    def stop_recording(self) -> float:
        """
        停止录音

        Returns:
            录音持续时间（秒）
        """
        duration = 0.0
        if self.recording_start_time > 0:
            duration = time.time() - self.recording_start_time

        self.recording = False
        self.recording_start_time = 0.0
        logger.debug(f"录音状态已更新: recording=False, duration={duration:.2f}s")
        return duration

    @property
    def is_connected(self) -> bool:
        """检查 WebSocket 是否已连接"""
        if self.websocket is None:
            return False
        try:
            return not self.websocket.closed
        except AttributeError:
            return self.websocket is not None

    def register_audio_file(self, task_id: str, file_path: Path) -> None:
        """
        注册音频文件

        Args:
            task_id: 任务ID
            file_path: 音频文件路径
        """
        self.audio_files[task_id] = file_path
        logger.debug(f"注册音频文件: task_id={task_id}, path={file_path}")

    def pop_audio_file(self, task_id: str) -> Optional[Path]:
        """
        获取并移除音频文件路径

        Args:
            task_id: 任务ID

        Returns:
            音频文件路径，如果不存在则返回 None
        """
        file_path = self.audio_files.pop(task_id, None)
        if file_path:
            logger.debug(f"获取音频文件: task_id={task_id}, path={file_path}")
        return file_path

    def set_output_text(self, text: str) -> None:
        """
        设置最近一次输出文本

        Args:
            text: 输出文本内容
        """
        self.last_output_text = text



