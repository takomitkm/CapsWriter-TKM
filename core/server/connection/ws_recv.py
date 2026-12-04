# coding: utf-8
"""
WebSocket 接收处理模块

处理客户端发送的音频数据，进行分段和缓冲，提交到识别队列。
"""

import json
import time
from base64 import b64decode

import websockets

from ..state import console
from ..schema import Task
from config_server import ServerConfig as Config
from core.protocol import AudioMessage
from core.constants import AudioFormat
from core.tools.my_status import Status
from .. import logger


# 麦克风接收状态指示器
status_mic = Status('正在接收音频', spinner='point')


# v1 输入上限（P1-1）。数值来自计划：单帧 6 MiB 覆盖现有 file 的
# 5,120,000 Base64 字节；分段 1–60 s，overlap < seg_duration 且 ≤ 5 s。
MAX_FRAME_B64_BYTES = 6 * 1024 * 1024
MIN_SEG_SECONDS = 1.0
MAX_SEG_SECONDS = 60.0
MAX_OVERLAP_SECONDS = 5.0


class AudioMessageError(ValueError):
    """v1 消息不合契约。调用方应拒绝该帧，不进入识别队列。"""


def _is_finite_float32(raw: bytes) -> bool:
    """抽样检查 float32 是否有限（NaN/Inf 会让识别引擎行为失控）。

    全量检查 6 MiB 帧太贵；小帧全查，大帧按步长抽查头部/尾部与均匀采样。
    """
    import math
    import struct

    count = len(raw) // 4
    if count == 0:
        return True
    if count <= 16384:
        indices = range(count)
    else:
        step = max(1, count // 16384)
        indices = list(range(0, count, step)) + [count - 1]
    for i in indices:
        value = struct.unpack_from('<f', raw, i * 4)[0]
        if not math.isfinite(value):
            return False
    return True


def validate_v1_message(msg: AudioMessage) -> None:
    """校验一条 v1 音频消息；不合格抛 AudioMessageError。"""
    if msg.source not in ('mic', 'file'):
        raise AudioMessageError(f'unsupported source: {msg.source!r}')

    try:
        seg = float(msg.seg_duration)
        overlap = float(msg.seg_overlap)
    except (TypeError, ValueError):
        raise AudioMessageError('seg_duration/seg_overlap 必须是数字') from None
    if not (MIN_SEG_SECONDS <= seg <= MAX_SEG_SECONDS):
        raise AudioMessageError(
            f'seg_duration 越界: {seg}（允许 {MIN_SEG_SECONDS}–{MAX_SEG_SECONDS}s）')
    if not (0.0 <= overlap < seg) or overlap > MAX_OVERLAP_SECONDS:
        raise AudioMessageError(f'seg_overlap 非法: {overlap}')

    if not isinstance(msg.data, str):
        raise AudioMessageError('data 必须是 base64 字符串')
    encoded = msg.data
    if len(encoded) > MAX_FRAME_B64_BYTES:
        raise AudioMessageError(f'单帧超过上限 {MAX_FRAME_B64_BYTES} 字节')
    if len(encoded) % 4 != 0:
        raise AudioMessageError('base64 长度必须是 4 的倍数')
    try:
        raw = b64decode(encoded, validate=True)
    except Exception as exc:  # binascii.Error 等
        raise AudioMessageError(f'base64 解码失败: {exc}') from None
    if len(raw) % 4 != 0:
        raise AudioMessageError('PCM 字节数必须是 4 的倍数（float32）')
    if not _is_finite_float32(raw):
        raise AudioMessageError('PCM 含 NaN/Inf')


class AudioCache:
    """
    音频缓冲区

    用于缓存接收到的音频数据，直到达到分段阈值后提交处理。
    """
    def __init__(self):
        self.chunks: bytes = b''    # 音频数据缓冲
        self.offset: float = 0.0    # 当前偏移时间（秒）
        self.byte_count: int = 0    # 累计接收字节数
        # 当前正在接收的 task_id：v1 同 socket 一次只允许一个任务，
        # 旧任务未结束就换 id 会混音（P1-1）。
        self.task_id: str = ''

    @property
    def duration(self) -> float:
        """缓冲区音频时长（秒）"""
        return AudioFormat.bytes_to_seconds(len(self.chunks))

    @property
    def total_duration(self) -> float:
        """累计接收的音频总时长（秒）"""
        return AudioFormat.bytes_to_seconds(self.byte_count)

    def reset(self) -> None:
        """重置缓冲区"""
        self.chunks = b''
        self.offset = 0.0
        self.byte_count = 0
        self.task_id = ''


async def message_handler(websocket, msg: AudioMessage, cache: AudioCache, app) -> None:
    """
    处理客户端发送的音频消息

    根据消息中的分段参数，将音频数据分段后提交到识别队列。
    """
    validate_v1_message(msg)
    if cache.chunks and cache.task_id and cache.task_id != msg.task_id:
        raise AudioMessageError(
            f'同连接不允许并行任务: 正在接收 {cache.task_id}，收到 {msg.task_id}')

    queue_in = app.state.queue_in

    global status_mic
    is_start = not bool(cache.chunks)
    socket_id = str(websocket.id)
    if is_start:
        cache.task_id = msg.task_id

    # 麦克风首次消息 → GPU 加速
    if is_start and msg.source == 'mic' and Config.gpu_boost_enabled:
        queue_in.put(Task(
            type='cmd',
            task_id='gpu_boost',
            data=b'', offset=0, overlap=0,
            socket_id=socket_id, is_final=False,
            time_start=0, time_submit=0,
            command='gpu_boost'
        ))

    # 从消息中获取分段参数
    seg_threshold = msg.seg_duration + msg.seg_overlap * 2

    try:
        # base64 解码音频数据（float32, 16kHz, mono）
        data = b64decode(msg.data)
        cache.chunks += data
        cache.byte_count += len(data)

        if not msg.is_final:
            # 打印状态消息
            if msg.source == 'mic':
                status_mic.start()
            if msg.source == 'file' and is_start:
                console.print('正在接收音频文件...')
                logger.info(f"开始接收音频文件，任务ID: {msg.task_id}")

            # 若缓冲已达到分段阈值，将片段作为任务提交
            segment_bytes = AudioFormat.seconds_to_bytes(msg.seg_duration + msg.seg_overlap)
            stride_bytes = AudioFormat.seconds_to_bytes(msg.seg_duration)

            while cache.duration >= seg_threshold:
                segment_data = cache.chunks[:segment_bytes]
                cache.chunks = cache.chunks[stride_bytes:]

                task = Task(
                    type=msg.source,
                    data=segment_data,
                    offset=cache.offset,
                    task_id=msg.task_id,
                    socket_id=socket_id,
                    overlap=msg.seg_overlap,
                    is_final=False,
                    time_start=msg.time_start,
                    time_submit=time.time(),
                    context=msg.context,
                    language=msg.language,
                )
                cache.offset += msg.seg_duration
                queue_in.put(task)
                logger.debug(
                    f"提交音频片段，任务ID: {msg.task_id}, "
                    f"偏移: {cache.offset}s, 缓冲区: {len(cache.chunks)} bytes"
                )

        else:  # is_final
            # 打印状态消息
            if msg.source == 'mic':
                status_mic.stop()
            elif msg.source == 'file':
                print(f'音频文件接收完毕，时长 {cache.total_duration:.2f}s')
                logger.info(f"音频文件接收完毕，任务ID: {msg.task_id}, 时长: {cache.total_duration:.2f}s")

            # 提交最终片段
            task = Task(
                type=msg.source,
                data=cache.chunks,
                offset=cache.offset,
                task_id=msg.task_id,
                socket_id=socket_id,
                overlap=msg.seg_overlap,
                is_final=True,
                time_start=msg.time_start,
                time_submit=time.time(),
                context=msg.context,
                language=msg.language,
            )
            queue_in.put(task)
            logger.debug(f"提交最终片段，任务ID: {msg.task_id}, 数据大小: {len(cache.chunks)} bytes")

            # 重置缓冲区
            cache.reset()

    except Exception as e:
        logger.error(f"音频数据处理错误，任务ID: {msg.task_id}: {e}", exc_info=True)
        raise


async def ws_recv(websocket, app) -> None:
    """
    WebSocket 接收主函数

    处理单个客户端连接，接收音频数据并分发处理。
    """
    global status_mic

    # 登记 socket 到连接池
    state = app.state
    sockets = state.sockets
    sockets_id = state.sockets_id
    socket_id = str(websocket.id)
    sockets[socket_id] = websocket
    sockets_id.append(socket_id)
    remote = websocket.remote_address
    console.print(f'[bold green]客户端已连接: {remote[0]}:{remote[1]}[/bold green]\n')
    logger.info(f"新客户端连接: {websocket}, ID: {socket_id}")

    # 创建音频缓冲区
    cache = AudioCache()

    # 接收并处理消息
    try:
        async for raw_message in websocket:
            # 使用协议类解析消息
            try:
                data = json.loads(raw_message)
                msg = AudioMessage.from_dict(data)
                # 处理音频数据
                await message_handler(websocket, msg, cache, app)
            except Exception as e:
                logger.error(f"消息解析失败: {str(e)}")
                continue

        logger.info(f"客户端正常关闭连接: {socket_id}")

    except websockets.ConnectionClosed:
        console.print("ConnectionClosed...")
        logger.warning(f"客户端连接已关闭: {socket_id}")
    except websockets.InvalidState:
        console.print("InvalidState...")
        logger.error(f"WebSocket 状态异常: {socket_id}")
    except Exception as e:
        console.print("Exception:", e)
        logger.error(f"WebSocket 接收异常，客户端ID {socket_id}: {e}", exc_info=True)
    finally:
        # 清理资源
        status_mic.stop()
        status_mic.on = False
        sockets.pop(socket_id, None)
        if socket_id in sockets_id:
            sockets_id.remove(socket_id)

        console.print(f'[bold red]客户端已断开: {remote[0]}:{remote[1]}[/bold red]\n')

        # 注意：session 清理由 TaskHandler 在子进程中定期执行
        # （通过检查 sockets_id 判断客户端是否已断开）
        logger.debug(f"客户端资源已清理: {socket_id}")
