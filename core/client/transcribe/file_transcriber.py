# coding: utf-8
"""
文件转录模块

提供 FileTranscriber 类用于将音视频文件转录为字幕。
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from config_client import ClientConfig as Config
from core.client.state import console
from core.client.connection import WebSocketManager
from core.client.deadline import FILE_RECEIPT_DEADLINE, FILE_STALL_DEADLINE
from core.protocol import AudioMessage, RecognitionMessage
from .media_tool import MediaTool
from .result_handler import ResultHandler
from . import logger
from core.tools.token_sync import sync_tokens_from_text

if TYPE_CHECKING:
    from core.client.state import ClientState
    from core.client.app import CapsWriterClient


class FileTranscriber:
    """
    文件转录器

    协调转录流程：
    1. 检查环境与文件
    2. 调用 MediaTool 提取音频
    3. 通过 WebSocket 发送数据
    4. 调用 ResultHandler 处理结果
    """

    def __init__(self, app: CapsWriterClient, file: Path):
        """
        初始化文件转录器

        Args:
            app: 客户端 App 实例
            file: 要转录的文件路径
        """
        self.app = app
        self.file = file
        self.task_id: Optional[str] = None
        self._audio_duration: float = 0.0

    @property
    def state(self) -> ClientState:
        """快捷访问状态单例"""
        return self.app.state

    @property
    def _ws_manager(self) -> 'WebSocketManager':
        """快捷访问桥接到 app.ws"""
        return self.app.ws

    async def check(self) -> bool:
        """检查转录条件"""
        # 检查文件是否存在
        if not self.file.exists():
            logger.error(f"文件不存在: {self.file}")
            return False

        # 检查媒体工具环境 (FFmpeg)
        if not MediaTool.check_environment():
            return False

        # 检查服务端连接
        if not await self._ws_manager.connect():
            logger.error("无法连接到服务端")
            return False


        return True

    async def send(self) -> bool:
        """发送音频数据到服务端 (异步流式处理)

        终包只在 ffmpeg 退出码为 0 且 stdout 已 EOF 后发送；
        解码失败/取消/发送失败不发终包，并终止回收子进程。

        Returns:
            True = 上传完成且终包已发送；False = 发送未完成
        """

        self.task_id = str(uuid.uuid1())
        console.print(f'\n任务标识：{self.task_id}')
        console.print(f'    处理文件：{self.file}')

        # 1. 预先获取时长
        self._audio_duration = await MediaTool.get_audio_duration(self.file)
        if self._audio_duration > 0:
            console.print(f'    音频长度：{self._audio_duration:.2f}s')

        logger.info(f"开始转录文件: {self.file}, 任务ID: {self.task_id}")

        # 2. 启动 FFmpeg 进程
        ffmpeg_cmd = MediaTool.build_ffmpeg_cmd(self.file)

        process = None
        stderr_lines: list = []
        try:
            process = await asyncio.create_subprocess_exec(
                *ffmpeg_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            if process.stdout is None:
                raise ConnectionError("无法读取 FFmpeg 输出")

            # stderr 有界持续消费：不阻塞 ffmpeg，失败时仅取最后几行做日志
            stderr_task = asyncio.create_task(self._consume_stderr(process, stderr_lines))

            # 分块大小：1分钟音频 (16000 * 4 * 60 bytes)
            chunk_size = 16000 * 4 * 60
            bytes_sent = 0
            progress = 0.0

            while True:
                # 解码停滞预算（单调钟）：ffmpeg 不再吐数据就判定上传/解码失败
                try:
                    data = await asyncio.wait_for(
                        process.stdout.read(chunk_size), timeout=FILE_STALL_DEADLINE)
                except asyncio.TimeoutError:
                    logger.error(
                        f"FFmpeg 输出停滞超过 {FILE_STALL_DEADLINE}s，终止上传，文件: {self.file}")
                    console.print(f'\n    文件解码停滞（>{FILE_STALL_DEADLINE}s），本次不提交识别')
                    await self._terminate_process(process)
                    return False
                if not data:
                    break

                bytes_sent += len(data)
                progress = bytes_sent / 4 / 16000
                if self._audio_duration > 0:
                    prog_str = f'    发送进度：{progress:.2f}s / {self._audio_duration:.2f}s'
                else:
                    prog_str = f'    发送进度：{progress:.2f}s'
                console.print(prog_str, end='\r')

                message = AudioMessage(
                    task_id=self.task_id,
                    source='file',
                    data=base64.b64encode(data).decode('utf-8'),
                    is_final=False,
                    time_start=time.time(),
                    seg_duration=Config.file_seg_duration,
                    seg_overlap=Config.file_seg_overlap,
                    context=Config.context,
                    language=Config.language,
                )
                if not await self._ws_manager.send(message):
                    raise ConnectionError("消息发送失败，连接可能已断开")

            # stdout 已 EOF：先确认 ffmpeg 正常退出，再发终包
            stderr_task.cancel()
            try:
                await stderr_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
            await self._terminate_process(process)
            if process.returncode != 0:
                tail = ''.join(stderr_lines[-5:])
                logger.error(f"FFmpeg 解码失败 rc={process.returncode}，不发送终包: {tail}")
                console.print(f'\n    FFmpeg 解码失败（rc={process.returncode}），本次不提交识别')
                return False
            # 空音轨（0 字节）或尾残字节（非 4 字节对齐的 float32）都不是完整成功
            if bytes_sent < 4:
                logger.error(f"FFmpeg 未产出有效音频帧（{bytes_sent} 字节），不发送终包")
                console.print('\n    未从文件中提取到音轨，本次不提交识别')
                return False
            if bytes_sent % 4 != 0:
                logger.error(f"FFmpeg 输出存在尾残字节（{bytes_sent % 4} 字节），不发送终包")
                console.print('\n    音频数据不完整（尾残字节），本次不提交识别')
                return False
            stderr_tail = ''.join(stderr_lines[-5:])
            if stderr_tail:
                logger.debug(f"FFmpeg stderr: {stderr_tail}")

            # 发送结束标志
            final_message = AudioMessage(
                task_id=self.task_id,
                source='file',
                data='',
                is_final=True,
                time_start=time.time(),
                seg_duration=Config.file_seg_duration,
                seg_overlap=Config.file_seg_overlap,
                context=Config.context,
                language=Config.language,
            )
            if not await self._ws_manager.send(final_message):
                raise ConnectionError("结束标志发送失败")

            if self._audio_duration == 0:
                self._audio_duration = progress
                console.print(f'    音频长度：{self._audio_duration:.2f}s')

            logger.debug("音频数据发送完成")
            return True

        except (ConnectionError, asyncio.TimeoutError) as e:
            logger.error(f"发送数据失败: {e}, 文件: {self.file}")
            if process is not None:
                await self._terminate_process(process)
            return False
        except Exception as e:
            logger.error(f"转录发送异常: {e}", exc_info=True)
            if process is not None:
                await self._terminate_process(process)
            return False

    @staticmethod
    async def _consume_stderr(process, sink: list) -> None:
        """有界消费子进程 stderr，避免管道写满阻塞；内容只进日志不进 UI。"""
        if process.stderr is None:
            return
        try:
            while True:
                line = await process.stderr.readline()
                if not line:
                    break
                sink.append(line.decode('utf-8', errors='replace'))
        except (ProcessLookupError, ValueError, OSError):
            pass

    @staticmethod
    async def _terminate_process(process) -> None:
        """回收子进程：terminate → 最多等 2 秒 → kill → wait。"""
        if process is None or process.returncode is not None:
            return
        try:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                process.kill()
                try:
                    await asyncio.wait_for(process.wait(), timeout=2.0)
                except (ProcessLookupError, OSError, asyncio.TimeoutError):
                    pass
        except (ProcessLookupError, OSError):
            pass

    async def receive(self) -> str:
        """接收转录结果：核对任务 ID，非终错误锁定失败，晚到终包忽略。

        Returns:
            终态字符串：'ok' / 'no_input' / 'no_speech' / 'no_text' /
            'failed' / 'cancelled' / 'error'
        """

        task_id = self.task_id
        message: Optional[RecognitionMessage] = None
        failed = False
        error_notified = False
        try:
            while True:
                # 回执停滞预算（单调钟）：服务端不再回帧就判定失败，不无限等待
                try:
                    msg = await asyncio.wait_for(
                        self._ws_manager.receive(), timeout=FILE_RECEIPT_DEADLINE)
                except asyncio.TimeoutError:
                    logger.error(
                        f"等待识别回执超时（{FILE_RECEIPT_DEADLINE}s），文件: {self.file}")
                    console.print(f'\n    等待识别结果超时（>{FILE_RECEIPT_DEADLINE}s），本次不保存')
                    return 'error'
                if not msg:
                    break

                if msg.task_id != task_id:
                    logger.warning(f"收到无关任务回帧，忽略: {msg.task_id}")
                    continue

                status = getattr(msg, 'status', '') or ''
                if msg.error and status not in ('no_input', 'no_speech', 'no_text'):
                    # 引擎失败/取消（含旧服务端无 status 只填 error 的帧）
                    logger.error(f"服务端识别失败: {msg.error}, 文件: {self.file}")
                    if not error_notified:
                        console.print(f'    识别失败：{msg.error}', style='bold red', markup=False)
                        error_notified = True
                    # 非终错误先锁定失败：后续成功终帧一律忽略，不再保存
                    failed = True
                    if msg.is_final:
                        return status if status in ('failed', 'cancelled') else 'failed'
                    continue

                if failed:
                    # 错误后晚到的终包忽略
                    continue

                console.print(f'    转录进度: {msg.duration:.2f}s', end='\r')
                if msg.is_final:
                    message = msg # 保持变量名兼容后续调用
                    break
        except ConnectionError as e:
            logger.error(f"{e}, 文件: {self.file}")
            return 'error'
        except Exception as e:
            logger.error(f"接收消息错误: {e}")
            return 'error'

        if message is None:
            if failed:
                return 'failed'
            logger.warning(f"未收到最终识别结果，跳过保存: {self.file}")
            return 'error'

        # 终帧交付条件：仅 status=ok 且非空文本才产出工件；
        # 空音轨（no_input）、no_speech/no_text、旧端空成功一律视为无可交付文本
        status = getattr(message, 'status', '') or 'ok'
        if status != 'ok' or not (message.text or '').strip():
            logger.warning(f"终帧无可交付文本（{status}），不保存: {self.file}")
            console.print(f'    识别结果为空（{status}），未保存文件')
            return status if status in ('no_input', 'no_speech', 'no_text', 'cancelled', 'failed') else 'no_text'

        # 应用热词并同步 tokens
        self._apply_hotwords(message)

        # 调用结果处理器进行保存和格式化
        text_display = ResultHandler.save_results(self.file, message)

        process_duration = message.time_complete - message.time_start
        console.print(f'\033[K    处理耗时：{process_duration:.2f}s')
        console.print(f'    识别结果：\n[green]{text_display}')

        logger.info(
            f"转录完成: {self.file}, 处理耗时: {process_duration:.2f}s, "
            f"文本长度: {len(text_display)}"
        )
        return 'ok'

    def _apply_hotwords(self, message: RecognitionMessage) -> None:
        """对识别结果应用热词替换并同步 tokens"""
        text_accu = message.text_accu or message.text
        corrected = text_accu

        # 1. 音素热词替换
        if Config.hot:
            correction = self.app.hotword.get_phoneme_corrector().correct(text_accu, k=10)
            corrected = correction.text
            # 记录热词匹配日志
            for origin, hw, score in correction.matches:
                logger.info(f"热词匹配: 「{origin}」→「{hw}」(分数={score:.2f})")
                console.print(f'    [cyan]热词匹配:[/] 「{origin}」→「[green]{hw}[/]」(分数={score:.2f})')
            for origin, hw, score in correction.similars:
                logger.debug(f"热词参考: 「{origin}」≈「{hw}」(分数={score:.2f})")

        # 2. 规则替换
        if Config.hot_rule:
            corrected = self.app.hotword.get_rule_corrector().substitute(corrected)

        # 3. 有变化则更新 message
        if corrected != text_accu:
            if message.tokens:
                # 有 tokens 时同步到 tokens，保持时间轴一致
                new_tokens, new_timestamps = sync_tokens_from_text(
                    message.tokens, message.timestamps, corrected
                )
                message.tokens = new_tokens
                message.timestamps = new_timestamps
            message.text_accu = corrected
            message.text = corrected
            logger.debug(f"热词修正: {text_accu[:60]} → {corrected[:60]}")

    async def close(self) -> None:
        """释放资源，关闭 WebSocket 连接"""
        await self._ws_manager.close()
