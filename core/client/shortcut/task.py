# coding: utf-8
"""
快捷键任务模块

管理单个快捷键的录音任务状态
"""

from __future__ import annotations
import asyncio
import time
import uuid
from threading import Event
from typing import TYPE_CHECKING, Optional

from . import logger
from ..deadline import MIC_TERMINAL_DEADLINE, await_terminal
from core.tools.window_detector import get_active_window_info, window_signature
from core.tools.my_status import Status
 
if TYPE_CHECKING:
    from core.client.shortcut.shortcut_config import Shortcut
    from core.client.state import ClientState
    from core.client.audio.recorder import AudioRecorder
    from core.client.app import CapsWriterClient



class ShortcutTask:
    """
    单个快捷键的录音任务

    跟踪每个快捷键独立的录音状态，防止互相干扰。
    """

    def __init__(self, app: CapsWriterClient, shortcut: Shortcut, recorder_class=None):
        """
        初始化快捷键任务

        Args:
            app: 客户端 App 实例
            shortcut: 快捷键配置
            recorder_class: AudioRecorder 类（可选，用于延迟导入）
        """
        self.app = app
        self.shortcut = shortcut
        self._recorder_class = recorder_class

        # 任务状态
        self.task: Optional[asyncio.Future] = None
        self.recording_start_time: float = 0.0
        self.is_recording: bool = False

        # hold_mode 状态跟踪
        self.pressed: bool = False
        self.released: bool = True
        self.event: Event = Event()

        # 线程池（用于 countdown）
        self.pool = None

        # 录音状态动画
        self._status = Status('开始录音', spinner='point')

        # 客户端会话代次：每次 launch 递增，用于终态幂等/迟到结果丢弃
        self._generation = 0

    @property
    def state(self) -> ClientState:
        """快捷访问状态单例"""
        return self.app.state

    def _get_recorder(self) -> AudioRecorder:
        """获取 AudioRecorder 实例"""
        if self._recorder_class is None:
            from core.client.audio.recorder import AudioRecorder
            self._recorder_class = AudioRecorder
        return self._recorder_class(self.app)

    def launch(self) -> None:
        """启动录音任务"""
        logger.info(f"[{self.shortcut.key}] 触发：开始录音")

        # 记录开始时间
        self.recording_start_time = time.time()
        self.is_recording = True
        self._generation += 1
        # 记录录音开始时的前台窗口签名：送字前要复核，防止识别期间用户
        # 切到别的窗口，把 A 窗口的话打进 B 窗口。
        self.target_window = window_signature(get_active_window_info())

        # 注册终态所有权：task_id 由 recorder 在启动时生成，这里先登记代次，
        # recorder.launch 后通过 state.register_pending 绑定实际 task_id
        self.state.current_generation = self._generation

        # 将开始标志放入队列
        asyncio.run_coroutine_threadsafe(
            self.state.queue_in.put({'type': 'begin', 'time': self.recording_start_time, 'data': None}),
            self.app.loop
        )

        # 更新录音状态
        self.state.start_recording(self.recording_start_time)

        # 打印动画：正在录音
        self._status.start()

        # 启动识别任务
        recorder = self._get_recorder()
        self.recorder = recorder
        # 预分配 task_id 并同步登记 pending：录音协程还没跑起来时也能立即取消
        task_id = getattr(recorder, 'task_id', None) or str(uuid.uuid1())
        recorder.task_id = task_id
        recorder.generation = self._generation
        self.state.register_pending(task_id, self._generation,
                                    getattr(self, 'target_window', '') or '')
        self.task = asyncio.run_coroutine_threadsafe(
            recorder.record_and_send(),
            self.app.loop,
        )

    def cancel(self) -> None:
        """取消录音任务（时间过短 / 超时）"""
        logger.debug(f"[{self.shortcut.key}] 取消录音任务（时间过短）")

        self.is_recording = False
        self.state.stop_recording()
        self._status.stop()

        # 取消即刻终结本地尝试：迟到结果回来时已无所有权，不会交付
        task_id = getattr(getattr(self, 'recorder', None), 'task_id', None)
        if task_id:
            finalize = getattr(self.state, 'finalize_attempt', None)
            if finalize is not None:
                finalize(task_id, 'cancelled')
            else:
                self.state.drop_pending(task_id)

        if self.task is None:
            return
        self.task.cancel()
        self.task = None

    def finish(self) -> None:
        """完成录音任务"""
        logger.info(f"[{self.shortcut.key}] 释放：完成录音")

        self.is_recording = False
        self.state.stop_recording()
        self._status.stop()

        asyncio.run_coroutine_threadsafe(
            self.state.queue_in.put({
                'type': 'finish',
                'time': time.time(),
                'data': None
            }),
            self.app.loop
        )

        # 松手 → 终态预算（单调钟）：超时即在本地终结本次尝试，
        # 服务端迟到结果一律丢弃，不再等它回来。
        task_id = getattr(getattr(self, 'recorder', None), 'task_id', None)
        if task_id:
            asyncio.run_coroutine_threadsafe(
                self._watch_terminal(task_id, self._generation),
                self.app.loop
            )

        # 执行 restore（可恢复按键 + 非阻塞模式）
        # 阻塞模式下按键不会发送到系统，状态不会改变，不需要恢复
        if self.shortcut.is_toggle_key() and not self.shortcut.suppress:
            self._restore_key()

    async def _watch_terminal(self, task_id: str, generation: int) -> None:
        """等待终态：超过预算仍未终结则本地终结并丢弃迟到结果。"""
        try:
            outcome = await await_terminal(
                self.state, task_id, generation, seconds=MIC_TERMINAL_DEADLINE)
            if outcome == 'timeout':
                logger.warning(
                    f"[{self.shortcut.key}] 等待终态超时（{MIC_TERMINAL_DEADLINE}s），"
                    f"本次尝试作废，任务ID: {task_id}"
                )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug(f"终态等待异常: {e}")

    def _restore_key(self) -> None:
        """恢复按键状态（防自捕获逻辑由 ShortcutManager 处理）"""
        # 通知管理器执行 restore
        # 防自捕获：管理器会设置 flag 再发送按键
        manager = self._manager_ref()
        if manager:
            logger.debug(f"[{self.shortcut.key}] 自动恢复按键状态 (suppress={self.shortcut.suppress})")
            manager.schedule_restore(self.shortcut.key)
        else:
            logger.warning(f"[{self.shortcut.key}] manager 引用丢失，无法 restore")
