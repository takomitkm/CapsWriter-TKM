# coding: utf-8
"""LAN v2 ASR 协议端点（D2）。

设计目标：
- **可选**：默认关闭（``ServerConfig.v2_enabled = False``），只在用户显式开启后监听；
  默认绑定 ``127.0.0.1``，不做 UPnP / 公网暴露。
- **复用既有识别管线**：v2 只负责协议、缓冲与鉴权，最终把整段音频包成一个
  ``Task(type='mic', is_final=True)`` 放进现有 ``queue_in``；结果由现有
  ``ws_send`` / ``TaskPipeline`` 回传，本模块不新编识别管线。
- **安全**：WSS（自签证书可接受，证书路径 + SHA-256 指纹固定），握手/首帧认证，
  未认证不接受音频；不记录音频、转写文本或认证凭据。

协议（JSON 文本帧；音频只走 chunk 的 Base64）：
    auth   {type, protocol, token}
    auth_ok{type, protocol, cert_sha256}
    start  {type, id(uuid), source:'mic', pcm:'f32le', sample_rate:16000, channels:1,
            language?, context?}
    start_ack {type, id, protocol, engine, limits}
    chunk  {type, id, seq(从1递增), data(base64 f32le)}
    partial{type, id, seq, received_ms, received_bytes, progress}   # 仅进度，无文本
    end    {type, id, seq(下一个 seq)}
    end_ack{type, id}
    cancel {type, id}
    final  {type, id, status, code, text, error, duration_ms}       # 每 id 最多一帧
    error  {type, code, message, id?}

单连接同一时刻只允许一个活动/待提交任务；任务按 ``(socket_id, task_id)`` 隔离。
松手（end）到结果有硬上限（默认 15s），超时后终态 ``timeout``，迟到结果一律忽略。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import ssl
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import websockets

from ..schema import Task

PROTOCOL = 'capswriter-asr.v2'
AUDIO_PCM = 'f32le'
AUDIO_RATE = 16000
AUDIO_CHANNELS = 1
MIN_AUDIO_SECONDS = 0.1

logger = logging.getLogger('capswriter.v2')


class V2Error(Exception):
    """v2 配置/协议基类异常。"""


class V2ConfigError(V2Error):
    """配置不足或不安全（缺证书、缺配对 token、非 loopback 明文等）。"""


class V2CertChanged(V2ConfigError):
    """证书指纹与配对时记录的不一致：必须重新配对。"""


def normalize_fingerprint(value: str) -> str:
    """把 ``sha256:AA:BB`` / ``AA:BB`` / ``AABB`` 统一成小写 64 位 hex。"""
    text = (value or '').strip().lower()
    if text.startswith('sha256:'):
        text = text[len('sha256:'):]
    return text.replace(':', '').replace(' ', '')


def cert_fingerprint(certfile: str) -> str:
    """返回 PEM 证书 DER 的 SHA-256（小写 hex），用于配对指纹固定。"""
    pem = Path(certfile).read_text(encoding='ascii')
    der = ssl.PEM_cert_to_DER_cert(pem)
    return hashlib.sha256(der).hexdigest()


def _is_loopback(addr: str) -> bool:
    return (addr or '').strip().lower() in {'127.0.0.1', '::1', 'localhost'}


@dataclass
class V2Settings:
    """v2 监听与安全参数。默认全部关闭/本机。"""

    enabled: bool = False
    addr: str = '127.0.0.1'
    port: int = 6017
    certfile: str = ''
    keyfile: str = ''
    pairing_token: str = ''
    pairing_cert_fp: str = ''          # 配对时记录的证书指纹；变化即要求重新配对
    allow_insecure_loopback: bool = False   # 仅测试/本机调试；非 loopback 一律拒绝
    result_timeout_seconds: float = 15.0
    max_audio_seconds: float = 60.0
    max_frame_bytes: int = 8 * 1024 * 1024
    metadata: Dict[str, Any] = field(default_factory=dict)

    def validate(self) -> None:
        """启动前校验；不安全/不完整配置直接失败（fail closed）。"""
        if not self.enabled:
            return
        if not (self.pairing_token or '').strip():
            raise V2ConfigError('v2 已开启但未配置配对 token（v2_pairing_token）')
        if not isinstance(self.port, int) or not (0 <= self.port <= 65535):
            raise V2ConfigError(f'v2 端口非法: {self.port!r}')
        if self.result_timeout_seconds <= 0:
            raise V2ConfigError('v2 结果硬上限必须大于 0')
        if self.max_audio_seconds <= 0:
            raise V2ConfigError('v2 音频上限必须大于 0')

        has_tls = bool((self.certfile or '').strip() or (self.keyfile or '').strip())
        if has_tls:
            if not ((self.certfile or '').strip() and (self.keyfile or '').strip()):
                raise V2ConfigError('v2 启用 TLS 时必须同时配置证书和私钥')
            if not Path(self.certfile).is_file():
                raise V2ConfigError(f'v2 证书不存在: {self.certfile}')
            if not Path(self.keyfile).is_file():
                raise V2ConfigError(f'v2 私钥不存在: {self.keyfile}')
            if self.pairing_cert_fp:
                actual = cert_fingerprint(self.certfile)
                if normalize_fingerprint(self.pairing_cert_fp) != actual:
                    raise V2CertChanged('服务端证书已变化，必须重新配对')
        else:
            if not self.allow_insecure_loopback:
                raise V2ConfigError('v2 未配置 TLS；仅允许在显式 allow_insecure_loopback 下绑定 loopback')
            if not _is_loopback(self.addr):
                raise V2ConfigError('v2 明文模式只允许绑定 127.0.0.1/::1/localhost')


@dataclass
class _TaskState:
    task_id: str
    started_wall: float
    started_mono: float
    seq_expected: int = 1
    buf: bytearray = field(default_factory=bytearray)
    samples: int = 0
    submitted: bool = False
    terminal: bool = False
    deadline: float = 0.0
    watchdog: Optional[asyncio.Task] = None


@dataclass
class _Connection:
    socket_id: str
    websocket: Any
    authed: bool = False
    current: Optional[_TaskState] = None
    seen_ids: set = field(default_factory=set)
    closed: bool = False
    send_lock: Optional[asyncio.Lock] = None


class V2AsrEndpoint:
    """单实例的 v2 协议端点；可独立挂到任意 websockets 服务器上。"""

    def __init__(
        self,
        settings: V2Settings,
        submit_task: Callable[[Task], None],
        register_socket: Optional[Callable[[str], None]] = None,
        unregister_socket: Optional[Callable[[str], None]] = None,
        clock: Optional[Callable[[], float]] = None,
    ):
        self.settings = settings
        self._submit_task = submit_task
        self._register_socket = register_socket
        self._unregister_socket = unregister_socket
        self._clock = clock or time.monotonic
        self._connections: Dict[str, _Connection] = {}
        self._server = None
        self._stop_event: Optional[asyncio.Event] = None
        self._stopped: Optional[asyncio.Event] = None
        self._started: Optional[asyncio.Event] = None
        self.cert_sha256 = ''
        if settings.certfile:
            try:
                self.cert_sha256 = cert_fingerprint(settings.certfile)
            except (OSError, ValueError):
                # 具体错误由 validate()/start() 报，构造阶段保持可注入测试
                self.cert_sha256 = ''

    # -- 生命周期 ---------------------------------------------------------
    async def start(self) -> None:
        """启动独立 WSS/WS 监听（server_manager 只在 v2_enabled 时调用）。"""
        self.settings.validate()
        ssl_ctx = None
        if self.settings.certfile:
            ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ssl_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ssl_ctx.load_cert_chain(self.settings.certfile, self.settings.keyfile)

        self._stop_event = asyncio.Event()
        self._stopped = asyncio.Event()
        self._started = asyncio.Event()
        try:
            async with websockets.serve(
                self.handle,
                self.settings.addr,
                self.settings.port,
                subprotocols=[PROTOCOL],
                ssl=ssl_ctx,
                max_size=self.settings.max_frame_bytes,
            ) as server:
                self._server = server
                self._started.set()
                logger.info(
                    'LAN v2 已监听 %s:%s (%s)',
                    self.settings.addr,
                    self.settings.port,
                    'WSS' if ssl_ctx else 'loopback-ws',
                )
                await self._stop_event.wait()
        finally:
            self._server = None
            if self._started is not None:
                self._started.clear()
            if self._stopped is not None:
                self._stopped.set()

    def request_stop(self) -> None:
        """同步请求停止（供 SocketManager.stop 这类同步收尾调用）。"""
        if self._stop_event is not None:
            self._stop_event.set()

    async def stop(self) -> None:
        self.request_stop()
        if self._stopped is not None:
            await self._stopped.wait()

    def owns_socket(self, socket_id: str) -> bool:
        return socket_id in self._connections

    def _new_socket_id(self) -> str:
        return 'v2:' + uuid.uuid4().hex

    # -- 连接/帧循环 -------------------------------------------------------
    async def handle(self, websocket) -> None:
        conn = _Connection(
            socket_id=self._new_socket_id(),
            websocket=websocket,
            send_lock=asyncio.Lock(),
        )
        self._connections[conn.socket_id] = conn
        if self._register_socket is not None:
            try:
                self._register_socket(conn.socket_id)
            except Exception as e:  # noqa: BLE001 - 注册失败不应拖垮连接
                logger.warning('v2 注册 socket 失败: %s', type(e).__name__)

        try:
            if getattr(websocket, 'subprotocol', None) != PROTOCOL:
                await self._error(conn, 'unsupported_version', '不支持的子协议')
                await self._close(websocket, 4400, 'unsupported protocol')
                return

            if self._header_authorized(websocket):
                conn.authed = True

            async for raw in websocket:
                if isinstance(raw, (bytes, bytearray)):
                    await self._error(conn, 'bad_frame', 'v2 只接受 JSON 文本帧')
                    continue
                try:
                    frame = json.loads(raw)
                except (TypeError, ValueError):
                    await self._error(conn, 'bad_frame', 'JSON 解析失败')
                    continue
                if not isinstance(frame, dict):
                    await self._error(conn, 'bad_frame', '帧必须是对象')
                    continue

                kind = frame.get('type')
                if not conn.authed:
                    if kind != 'auth':
                        await self._error(conn, 'unauthenticated', '认证前不接受音频/任务')
                        await self._close(websocket, 4401, 'unauthenticated')
                        return
                    if not await self._handle_auth(conn, frame):
                        await self._close(websocket, 4401, 'auth failed')
                        return
                    continue

                if kind == 'auth':
                    await self._send_auth_ok(conn)
                elif kind == 'start':
                    await self._handle_start(conn, frame)
                elif kind == 'chunk':
                    await self._handle_chunk(conn, frame)
                elif kind == 'end':
                    await self._handle_end(conn, frame)
                elif kind == 'cancel':
                    await self._handle_cancel(conn, frame)
                else:
                    await self._error(conn, 'bad_frame', '未知帧类型', conn.current.task_id if conn.current else None)

        except websockets.ConnectionClosed:
            pass
        except Exception as e:  # noqa: BLE001 - 单连接异常不能拖垮监听
            logger.warning('v2 连接异常 [%s]: %s', conn.socket_id[:12], type(e).__name__)
        finally:
            conn.closed = True
            current = conn.current
            if current is not None:
                current.terminal = True
                self._cancel_watchdog(current)
            self._connections.pop(conn.socket_id, None)
            if self._unregister_socket is not None:
                try:
                    self._unregister_socket(conn.socket_id)
                except Exception as e:  # noqa: BLE001
                    logger.warning('v2 注销 socket 失败: %s', type(e).__name__)

    def _header_authorized(self, websocket) -> bool:
        headers = None
        request = getattr(websocket, 'request', None)
        if request is not None:
            headers = getattr(request, 'headers', None)
        if headers is None:
            headers = getattr(websocket, 'request_headers', None)
        if headers is None:
            return False
        try:
            value = headers.get('Authorization')
        except Exception:  # noqa: BLE001
            return False
        if not value or not value.startswith('Bearer '):
            return False
        return self._token_ok(value[len('Bearer '):].strip())

    def _token_ok(self, token: Any) -> bool:
        expected = (self.settings.pairing_token or '').strip()
        if not expected or not isinstance(token, str):
            return False
        return hmac.compare_digest(token, expected)

    async def _handle_auth(self, conn: _Connection, frame: dict) -> bool:
        if frame.get('protocol') not in (None, PROTOCOL):
            await self._error(conn, 'unsupported_version', '协议版本不匹配')
            return False
        if not self._token_ok(frame.get('token')):
            await self._error(conn, 'auth_failed', '配对凭据无效')
            return False
        conn.authed = True
        await self._send_auth_ok(conn)
        return True

    async def _send_auth_ok(self, conn: _Connection) -> None:
        await self._send(conn, {
            'type': 'auth_ok',
            'protocol': PROTOCOL,
            'cert_sha256': self.cert_sha256 or None,
        })

    async def _handle_start(self, conn: _Connection, frame: dict) -> None:
        current = conn.current
        if current is not None and not current.terminal:
            await self._error(conn, 'task_in_progress', '连接已有活动/待提交任务',
                              current.task_id)
            return

        task_id = frame.get('id')
        if not isinstance(task_id, str):
            await self._error(conn, 'bad_task_id', 'id 必须是 UUID 字符串')
            return
        try:
            uuid.UUID(task_id)
        except (ValueError, AttributeError, TypeError):
            await self._error(conn, 'bad_task_id', 'id 必须是 UUID 字符串')
            return
        if task_id in conn.seen_ids:
            await self._error(conn, 'duplicate_task', '同连接同 id 不能重放', task_id)
            return
        if frame.get('source') != 'mic':
            await self._error(conn, 'unsupported_source', 'v2 目前只接受 mic', task_id)
            return
        if (frame.get('pcm') != AUDIO_PCM
                or frame.get('sample_rate') != AUDIO_RATE
                or frame.get('channels') != AUDIO_CHANNELS):
            await self._error(conn, 'unsupported_format',
                              '只接受 f32le/16000/mono', task_id)
            return

        language = frame.get('language') or 'auto'
        context = frame.get('context') or ''
        if not isinstance(language, str) or len(language) > 32:
            await self._error(conn, 'bad_request', 'language 非法', task_id)
            return
        if not isinstance(context, str) or len(context) > 4096:
            await self._error(conn, 'bad_request', 'context 非法', task_id)
            return

        conn.seen_ids.add(task_id)
        conn.current = _TaskState(
            task_id=task_id,
            started_wall=time.time(),
            started_mono=self._clock(),
        )
        await self._send(conn, {
            'type': 'start_ack',
            'id': task_id,
            'protocol': PROTOCOL,
            'engine': dict(self.settings.metadata),
            'limits': {
                'max_audio_seconds': self.settings.max_audio_seconds,
                'result_timeout_seconds': self.settings.result_timeout_seconds,
                'chunk_seq_start': 1,
                'pcm': AUDIO_PCM,
                'sample_rate': AUDIO_RATE,
                'channels': AUDIO_CHANNELS,
            },
        })

    async def _handle_chunk(self, conn: _Connection, frame: dict) -> None:
        ts = conn.current
        if ts is None:
            await self._error(conn, 'no_task', 'chunk 前必须先 start')
            return
        if ts.terminal or ts.submitted:
            await self._error(conn, 'task_closed', '任务已提交或已终态', ts.task_id)
            return
        if frame.get('id') != ts.task_id:
            await self._error(conn, 'bad_task', 'chunk 的 id 与当前任务不一致', ts.task_id)
            return

        seq = frame.get('seq')
        if isinstance(seq, bool) or not isinstance(seq, int):
            await self._error(conn, 'bad_seq', 'seq 必须是整数', ts.task_id)
            return
        if seq != ts.seq_expected:
            await self._error(conn, 'bad_seq', 'seq 乱序或重复', ts.task_id)
            await self._close(conn.websocket, 4402, 'bad seq')
            return

        data_text = frame.get('data')
        if not isinstance(data_text, str) or not data_text:
            await self._error(conn, 'bad_audio', 'chunk.data 必须是 Base64 字符串', ts.task_id)
            return
        try:
            data = base64.b64decode(data_text, validate=True)
        except (binascii.Error, ValueError):
            await self._error(conn, 'bad_audio', 'Base64 解码失败', ts.task_id)
            return
        if not data or len(data) % 4 != 0:
            await self._error(conn, 'bad_audio', '音频必须是 f32le（4 字节对齐）', ts.task_id)
            return

        max_bytes = int(self.settings.max_audio_seconds * AUDIO_RATE * 4)
        if len(ts.buf) + len(data) > max_bytes:
            await self._finish(conn, ts, 'failed', 'audio_too_large', error='音频超过上限')
            return

        ts.buf.extend(data)
        ts.samples += len(data) // 4
        ts.seq_expected += 1
        await self._send(conn, {
            'type': 'partial',
            'id': ts.task_id,
            'seq': seq,
            'received_ms': int(ts.samples * 1000 / AUDIO_RATE),
            'received_bytes': len(ts.buf),
            'progress': min(1.0, len(ts.buf) / max_bytes),
        })

    async def _handle_end(self, conn: _Connection, frame: dict) -> None:
        ts = conn.current
        if ts is None:
            await self._error(conn, 'no_task', 'end 前必须先 start')
            return
        if ts.terminal or ts.submitted:
            await self._error(conn, 'task_closed', '任务已提交或已终态', ts.task_id)
            return
        if frame.get('id') != ts.task_id:
            await self._error(conn, 'bad_task', 'end 的 id 与当前任务不一致', ts.task_id)
            return

        seq = frame.get('seq')
        if isinstance(seq, bool) or not isinstance(seq, int) or seq != ts.seq_expected:
            await self._error(conn, 'bad_seq', 'end 的 seq 必须是下一个序号', ts.task_id)
            await self._close(conn.websocket, 4402, 'bad seq')
            return

        duration = ts.samples / AUDIO_RATE
        if duration < MIN_AUDIO_SECONDS:
            await self._finish(conn, ts, 'no_input', 'no_input', error='没有有效音频输入')
            return

        task = Task(
            type='mic',
            data=bytes(ts.buf),
            offset=0.0,
            overlap=0.0,
            task_id=ts.task_id,
            socket_id=conn.socket_id,
            is_final=True,
            time_start=ts.started_wall,
            time_submit=time.time(),
            context=frame.get('context') or '',
            language=frame.get('language') or 'auto',
            samplerate=AUDIO_RATE,
            redact=True,
        )
        ts.submitted = True
        ts.deadline = self._clock() + self.settings.result_timeout_seconds
        # 释放缓冲（任务里已持有副本）
        ts.buf = bytearray()
        await self._send(conn, {'type': 'end_ack', 'id': ts.task_id})

        try:
            self._submit_task(task)
        except Exception as e:  # noqa: BLE001
            logger.warning('v2 提交识别任务失败 [%s]: %s', ts.task_id[:8], type(e).__name__)
            await self._finish(conn, ts, 'failed', 'submit_error', error='提交识别任务失败')
            return

        ts.watchdog = asyncio.create_task(self._watchdog(conn, ts))

    async def _handle_cancel(self, conn: _Connection, frame: dict) -> None:
        ts = conn.current
        task_id = frame.get('id')
        if ts is None or (task_id is not None and task_id != ts.task_id):
            # 已终态的 id 再 cancel 静默忽略（终态最多一帧）
            if ts is not None and ts.terminal and task_id == ts.task_id:
                return
            await self._error(conn, 'unknown_task', '没有可取消的任务', task_id)
            return
        if ts.terminal:
            return
        await self._finish(conn, ts, 'cancelled', 'cancelled', error='已取消')

    # -- 结果回传 ---------------------------------------------------------
    async def deliver_result(self, result) -> None:
        """由现有 ws_send 调用：把管线 Result 转成 v2 final/partial。"""
        conn = self._connections.get(getattr(result, 'socket_id', ''))
        if conn is None:
            return
        ts = conn.current
        if ts is None or ts.task_id != getattr(result, 'task_id', None) or ts.terminal:
            return
        if not getattr(result, 'is_final', False):
            await self._send(conn, {
                'type': 'partial',
                'id': ts.task_id,
                'received_ms': int(float(getattr(result, 'duration', 0.0)) * 1000),
                'received_bytes': 0,
                'progress': 1.0,
            })
            return

        status = getattr(result, 'status', '') or ''
        text = getattr(result, 'text', '') or ''
        if not status:
            status = 'ok' if text.strip() else 'no_text'
        code = getattr(result, 'code', '') or ('' if status == 'ok' else status)
        error = getattr(result, 'error', '') or ''
        duration_ms = int(float(getattr(result, 'duration', 0.0)) * 1000)
        await self._finish(conn, ts, status, code, text=text, error=error,
                           duration_ms=duration_ms)

    async def _finish(self, conn: _Connection, ts: _TaskState, status: str,
                      code: str = '', text: str = '', error: str = '',
                      duration_ms: int = 0) -> None:
        if ts.terminal:
            return
        ts.terminal = True
        self._cancel_watchdog(ts)
        ts.buf = bytearray()
        await self._send(conn, {
            'type': 'final',
            'id': ts.task_id,
            'status': status,
            'code': code or '',
            'text': text or '',
            'error': error or '',
            'duration_ms': duration_ms,
        })

    async def _watchdog(self, conn: _Connection, ts: _TaskState) -> None:
        interval = max(0.005, min(0.05, self.settings.result_timeout_seconds / 10.0))
        try:
            while not ts.terminal and not conn.closed:
                await asyncio.sleep(interval)
                if ts.terminal or conn.closed:
                    return
                if self._clock() >= ts.deadline:
                    await self._finish(conn, ts, 'timeout', 'timeout', error='识别超时')
                    return
        except asyncio.CancelledError:
            raise

    @staticmethod
    def _cancel_watchdog(ts: _TaskState) -> None:
        wd = ts.watchdog
        ts.watchdog = None
        if wd is not None and not wd.done():
            wd.cancel()

    # -- 发送 -------------------------------------------------------------
    async def _send(self, conn: _Connection, payload: dict) -> None:
        if conn.closed:
            return
        lock = conn.send_lock
        if lock is None:
            lock = conn.send_lock = asyncio.Lock()
        try:
            async with lock:
                await conn.websocket.send(json.dumps(payload, ensure_ascii=False))
        except websockets.ConnectionClosed:
            conn.closed = True
        except Exception as e:  # noqa: BLE001
            logger.warning('v2 发送失败 [%s]: %s', conn.socket_id[:12], type(e).__name__)

    async def _error(self, conn: _Connection, code: str, message: str,
                     task_id: Optional[str] = None) -> None:
        payload = {'type': 'error', 'code': code, 'message': message}
        if task_id:
            payload['id'] = task_id
        await self._send(conn, payload)

    @staticmethod
    async def _close(websocket, code: int, reason: str) -> None:
        try:
            await websocket.close(code=code, reason=reason)
        except websockets.ConnectionClosed:
            pass


def _runtime_metadata(model_type: str, backend: str) -> dict:
    """start_ack 里回报的能力元数据。

    优先读 worker 写出的 logs/runtime.json（requested/effective 引擎与设备、
    语言、时间戳质量）；读不到就退回配置层能确定的最小集合，不虚报。
    """
    meta = {
        'engine': model_type,
        'model_type': model_type,
        'backend': backend,
        'language': 'auto',
    }
    try:
        from pathlib import Path
        import json
        root = Path(__file__).resolve().parents[3]
        report = json.loads((root / 'logs' / 'runtime.json').read_text(encoding='utf-8'))
        for key in ('requested_engine', 'effective_engine', 'requested_device',
                    'effective_device', 'language', 'timestamp_quality'):
            if key in report:
                meta[key] = report[key]
    except Exception:
        pass
    return meta


def settings_from_config(config) -> V2Settings:
    """从 ServerConfig 构造 v2 设置；不回显 token。"""

    def text(name: str, default: str = '') -> str:
        value = getattr(config, name, default)
        return str(value).strip() if value is not None else default

    def number(name: str, default: float) -> float:
        value = getattr(config, name, default)
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    port = getattr(config, 'v2_port', 6017)
    try:
        port = int(port)
    except (TypeError, ValueError):
        port = 6017

    backend = text('v2_backend') or text('model_type') or 'local'
    return V2Settings(
        enabled=bool(getattr(config, 'v2_enabled', False)),
        addr=text('v2_addr', '127.0.0.1') or '127.0.0.1',
        port=port,
        certfile=text('v2_certfile'),
        keyfile=text('v2_keyfile'),
        pairing_token=text('v2_pairing_token'),
        pairing_cert_fp=text('v2_pairing_cert_fp'),
        allow_insecure_loopback=bool(getattr(config, 'v2_allow_insecure_loopback', False)),
        result_timeout_seconds=number('v2_result_timeout_seconds', 15.0),
        max_audio_seconds=number('v2_max_audio_seconds', 60.0),
        metadata=_runtime_metadata(text('model_type') or 'unknown', backend),
    )
