# coding: utf-8
"""
音频录制模块

提供 AudioRecorder 类用于管理录音会话，包括开始录音、
发送音频数据到服务端、结束录音等功能。
"""

from __future__ import annotations

import asyncio
import base64
import uuid
from typing import TYPE_CHECKING, Optional

import numpy as np
import websockets

from config_client import ClientConfig as Config
from core.client.state import console
from core.client.audio.file_manager import AudioFileManager
from core.client.connection import WebSocketManager
from core.protocol import AudioMessage
from . import logger

if TYPE_CHECKING:
    from core.client.state import ClientState
    from core.client.app import CapsWriterClient

# 日志记录器


def to_16k_float(data) -> bytes:
    """48kHz float32 (frames, channels) -> 16kHz mono Float32LE 字节。

    每 3 帧取平均做抗混叠下采样；不能用 data[::3]（只抽点，会跳过拼接块里
    除首帧外的数据，导致阈值前缓存与过阈值当前块丢失）。
    """
    array = np.asarray(data, dtype=np.float32)
    if array.ndim == 1:
        array = array.reshape(-1, 1)
    frames = array.shape[0]
    use = frames - (frames % 3)
    if use:
        array = array[:use].reshape(-1, 3, array.shape[1]).mean(axis=1)
    return np.mean(array, axis=1).astype(np.float32).tobytes()


class AudioRecorder:
    """
    音频录制器
    
    管理一次完整的录音会话，包括：
    - 从音频流接收数据
    - 可选地保存到本地文件
    - 将音频数据发送到识别服务端
    """
    
    def __init__(self, app: CapsWriterClient):
        """
        初始化录制器
        
        Args:
            app: 客户端 App 实例
        """
        self.app = app
        self.task_id: Optional[str] = None
        self.generation: Optional[int] = None
        self._file_manager: Optional[AudioFileManager] = None
        self._start_time: float = 0.0
        self._duration: float = 0.0
        self._cache: list = []
        self._send_failed: bool = False
        self._failure_reason: str = ''

    @property
    def state(self) -> ClientState:
        """快捷访问状态单例"""
        return self.app.state

    @property
    def _ws_manager(self) -> WebSocketManager:
        """快捷访问桥接到 app.ws"""
        return self.app.ws
    
    def _fail_attempt(self, reason: str) -> None:
        """任一次发送失败即终结整个尝试：撤销所有权，不再续发后续帧。

        计划要求“一次发送失败整个尝试失效”：本地立即失效，新连接也不会
        接续旧段；迟到结果因 pending 已撤销而无法交付。
        """
        if self._send_failed:
            return
        self._send_failed = True
        self._failure_reason = reason
        task_id = self.task_id
        if task_id:
            finalize = getattr(self.state, 'finalize_attempt', None)
            if finalize is not None:
                finalize(task_id, 'send_failed')
            else:
                drop = getattr(self.state, 'drop_pending', None)
                if drop is not None:
                    drop(task_id)
            self.state.pop_audio_file(task_id)
        logger.warning(f"录音尝试已失效（{reason}），任务ID: {task_id}")
        console.print(f'    录音已中断（{reason}），本次结果作废\n')

    async def _send_message(self, message: AudioMessage) -> None:
        """发送消息到服务端；任一次失败即终结整个尝试，不重试、不续段。"""
        if self._send_failed:
            return
        try:
            if not self._ws_manager.is_connected:
                raise ConnectionError('服务端未连接')
            success = await self._ws_manager.send(message)
            if not success:
                raise ConnectionError('消息发送失败')
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self._fail_attempt(str(e) or type(e).__name__)
    
    def _drain_queue(self) -> int:
        """排空共享 queue_in 的残留（begin / 阈值前 data），避免污染下一次会话。"""
        drained = 0
        while True:
            try:
                self.state.queue_in.get_nowait()
                self.state.queue_in.task_done()
                drained += 1
            except asyncio.QueueEmpty:
                break
        return drained

    async def record_and_send(self) -> None:
        """
        录音并发送数据

        从队列中读取音频数据，保存到文件（如果启用），
        并发送到服务端进行识别。
        """
        try:
            # 任务 ID：launch 时可能已预分配（便于立即取消），这里只补空缺
            task_id = self.task_id or str(uuid.uuid1())
            self.task_id = task_id
            logger.debug(f"创建录音任务，任务ID: {task_id}")

            # P0-4：注册终态所有权（本次会话代次 + 目标窗口），
            # 迟到/重复/串窗的 final 由 ResultProcessor 依据 pending 拒绝
            generation = getattr(self, 'generation', None)
            if generation is None:
                generation = getattr(self.state, 'current_generation', 0)
            registered = self.state.register_pending(task_id, generation)
            if registered is False:
                # 已在 launch 之后被取消/超时/断线终结：不得复活本次尝试
                drained = self._drain_queue()
                logger.debug(
                    f"录音任务已终结，跳过发送，任务ID: {task_id}，排空残留 {drained} 条")
                return

            self._start_time = 0.0
            self._duration = 0.0
            self._cache = []
            
            # 音频文件管理
            file_path = None
            if Config.save_audio:
                self._file_manager = AudioFileManager()
            
            # 从队列读取数据
            while task := await self.state.queue_in.get():
                self.state.queue_in.task_done()
                
                if task['type'] == 'begin':
                    self._start_time = task['time']
                    logger.debug(f"录音开始，时间戳: {self._start_time}")
                    
                elif task['type'] == 'data':
                    # 尝试已失效：仍消费队列（保持流干净），但不再发送任何帧
                    if self._send_failed:
                        continue

                    # 在阈值之前积攒音频数据
                    if task['time'] - self._start_time < Config.threshold:
                        self._cache.append(task['data'])
                        continue
                    
                    # 创建音频文件
                    if Config.save_audio and self._file_manager and file_path is None:
                        file_path, _ = self._file_manager.create(
                            task['data'].shape[1],
                            self._start_time
                        )
                        self.state.register_audio_file(self.task_id, file_path)
                        logger.debug(f"创建音频文件: {file_path}")
                    
                    # 获取音频数据：阈值前缓存的块 + 本次过阈值的块，
                    # 固定一次拼接顺序（cache 在前、current 在后），两块都不能丢
                    if self._cache:
                        data = np.concatenate(self._cache + [task['data']])
                        self._cache.clear()
                    else:
                        data = task['data']
                    
                    # 保存音频至本地文件
                    self._duration += len(data) / 48000
                    if Config.save_audio and self._file_manager:
                        self._file_manager.write(data)
                    
                    # 发送音频数据用于识别
                    # 48kHz -> 16kHz：每 3 帧取平均（抗混叠），再平均声道
                    message = AudioMessage(
                        task_id=self.task_id,
                        source='mic',
                        data=base64.b64encode(to_16k_float(data)).decode('utf-8'),
                        is_final=False,
                        time_start=self._start_time,
                        seg_duration=Config.mic_seg_duration,
                        seg_overlap=Config.mic_seg_overlap,
                        context=Config.context,
                        language=Config.language,
                    )
                    asyncio.create_task(self._send_message(message))
                    
                elif task['type'] == 'finish':
                    # 尝试已失效（发送失败/取消/断线）：不再补发缓存帧与终帧
                    if self._send_failed:
                        if Config.save_audio and self._file_manager:
                            self._file_manager.finish()
                        logger.info(f"录音尝试已失效，不发送终帧，任务ID: {self.task_id}")
                        break

                    # 如果有缓存的数据未发送，先发送缓存
                    if self._cache:
                        data = np.concatenate(self._cache)
                        self._cache.clear()
                        
                        self._duration += len(data) / 48000
                        if Config.save_audio and self._file_manager:
                            self._file_manager.write(data)

                        message = AudioMessage(
                            task_id=self.task_id,
                            source='mic',
                            data=base64.b64encode(to_16k_float(data)).decode('utf-8'),
                            is_final=False,
                            time_start=self._start_time,
                            seg_duration=Config.mic_seg_duration,
                            seg_overlap=Config.mic_seg_overlap,
                            context=Config.context,
                            language=Config.language,
                        )
                        asyncio.create_task(self._send_message(message))

                    # 完成写入本地文件
                    if Config.save_audio and self._file_manager:
                        self._file_manager.finish()
                        logger.debug("完成音频文件写入")
                    
                    console.print(f'任务标识：{self.task_id}')
                    console.print(f'    录音时长：{self._duration:.2f}s')
                    logger.info(f"录音任务完成，任务ID: {self.task_id}, 时长: {self._duration:.2f}s")
                    
                    # 告诉服务端音频片段结束了
                    message = AudioMessage(
                        task_id=self.task_id,
                        source='mic',
                        data='',
                        is_final=True,
                        time_start=self._start_time,
                        seg_duration=Config.mic_seg_duration,
                        seg_overlap=Config.mic_seg_overlap,
                        context=Config.context,
                        language=Config.language,
                    )
                    asyncio.create_task(self._send_message(message))
                    break

        except asyncio.CancelledError:
            # 录音被取消（短按时间过短 / 单击模式超时取消）。
            # 此时本会话的 begin 以及阈值前积攒的 data 可能还残留在全局
            # queue_in 中，而该队列由所有录音会话共用。若不清理，下一次
            # record_and_send() 会读到带旧 task_id 语义的脏数据，导致
            # 「前文丢失 / 旧结果混入」的串线问题。
            drained = self._drain_queue()
            logger.debug(
                f"录音任务被取消，已排空队列残留 {drained} 条，任务ID: {self.task_id}"
            )
            # 取消即终结本地尝试：迟到结果回来时已无所有权，不会交付
            if self.task_id and not self._send_failed:
                finalize = getattr(self.state, 'finalize_attempt', None)
                if finalize is not None:
                    finalize(self.task_id, 'cancelled')
            raise

        except Exception as e:
            logger.error(f"录音任务错误: {e}", exc_info=True)
    
    def get_file_manager(self) -> Optional[AudioFileManager]:
        """获取当前的文件管理器"""
        return self._file_manager
