# coding: utf-8
"""CrispASR 常驻 HTTP 服务的客户端：拉起、健康检查、按请求送 WAV。

为什么是常驻服务而不是每次调 crispasr.exe：
CLI 每跑一次都要重新加载 2.51 GB（q8_0，2,506,723,200 B）的 qwen3 GGUF
（本机实测冷 30.6 s / 热 8.6 s），
语音输入等不起。`crispasr.exe --server` 把模型只加载一次，之后每次 POST 只做推理
（16.45 s 音频实测 3.1 s）。这里用标准库 http.client 说话，不额外依赖任何 HTTP 包；
优先走 v0.8.37 文档化的 `/v1/audio/transcriptions`，旧版本没有该路由时回退 `/inference`。
"""
import http.client
import io
import json
import os
import socket
import subprocess
import threading
import time
import uuid
import wave
from pathlib import Path

import numpy as np

from .. import logger

IS_WIN = os.name == "nt"
ROOT = Path(__file__).resolve().parents[4]

# 网络预算与端点（CrispASR v0.8.37 已文档化 /v1/audio/transcriptions）。
CONNECT_TIMEOUT = 1.0            # 建连上限；响应等待另算，不能把长推理误杀
SEND_TIMEOUT = 5.0              # 单次写请求体上限（本地 loopback 足够）
HEALTH_TIMEOUT = 2.0            # /health 总期限
MAX_RESPONSE_BYTES = 8 << 20    # 单次响应体上限（转写文本远小于此）
READ_CHUNK = 64 * 1024
HEALTH_POLL_INTERVAL = 0.25
RETRY_BACKOFF = (1.0, 2.0, 4.0)
MAX_RETRIES = 3
TRANSCRIPTIONS_PATH = "/v1/audio/transcriptions"
LEGACY_INFERENCE_PATH = "/inference"


class CrispAsrError(RuntimeError):
    """客户端错误基类；category 供上层区分是否值得显式重试。"""
    category = "error"
    retryable = False


class CrispAsrConnectError(CrispAsrError):
    """建连失败（请求还没发出去），显式重试是安全的。"""
    category = "connect"
    retryable = True


class CrispAsrTimeoutError(CrispAsrError):
    """超时或响应中断：POST 可能已被算过，结果不明，不自动重发。"""
    category = "timeout"
    retryable = False


class CrispAsrHTTPError(CrispAsrError):
    category = "http"
    retryable = False

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = int(status)


class CrispAsrPermanentError(CrispAsrHTTPError):
    """4xx：请求本身永久错误，重发同一请求不会好。"""
    category = "http_permanent"


class CrispAsrUnavailableError(CrispAsrHTTPError):
    """5xx：服务暂时不可用，可有限退避重试。"""
    category = "http_unavailable"
    retryable = True


class CrispAsrProtocolError(CrispAsrError):
    """响应不是可用的 CrispASR JSON（坏 JSON / 坏 UTF-8 / 缺 text / 超尺寸）。"""
    category = "protocol"


def _wav_bytes(pcm, sr: int) -> bytes:
    pcm = np.asarray(pcm, dtype=np.float32).reshape(-1)
    pcm = np.clip(pcm, -1.0, 1.0)
    data = (pcm * 32767.0).astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(sr))
        w.writeframes(data)
    return buf.getvalue()


class CrispAsrServerClient:
    def __init__(self, config):
        self.cfg = config
        self._proc = None
        self._log = None
        self._port = None
        self._lock = threading.Lock()
        self._log_path = ROOT / "logs" / "crispasr_qwen3_server.log"
        self._pid_path = ROOT / "logs" / "crispasr_qwen3_server.pid"
        # 连续超时计数：用于判断服务是否卡死需要重启
        self._consecutive_timeouts = 0
        # None = 还没定端点（先试文档化的新端点）；已定则记住成功/回退的那条
        self._endpoint = None

    # ---------- 生命周期 ----------
    @staticmethod
    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    def _cmd(self):
        c = self.cfg
        cmd = [c.exe_path, "--server",
               "--host", "127.0.0.1", "--port", str(self._port),
               "--backend", c.backend,
               "-m", c.model_path,
               "--gpu-backend", c.gpu_backend]
        if c.language:
            cmd += ["-l", c.language]
        return cmd

    def _kill_stale(self):
        """上一次服务端被强杀时 crispasr 会变成孤儿并占着显存。
        按上次记下的 PID 收尾；/FI 限定镜像名，PID 被复用时也伤不到别的进程。"""
        try:
            pid = int(self._pid_path.read_text().strip())
        except Exception:
            return
        try:
            r = subprocess.run(
                ["taskkill", "/PID", str(pid), "/FI", "IMAGENAME eq crispasr.exe", "/F"],
                capture_output=True, text=True, timeout=15,
                creationflags=subprocess.CREATE_NO_WINDOW if IS_WIN else 0)
            if r.returncode == 0:
                logger.info(f"已清理上次残留的 CrispASR 服务 PID={pid}")
        except Exception:
            pass
        try:
            self._pid_path.unlink()
        except Exception:
            pass

    def start(self, timeout=None):
        c = self.cfg
        for p in (c.exe_path, c.model_path):
            if not os.path.exists(p):
                raise CrispAsrError(f"Qwen3-ASR 缺件：{p}")
        self._kill_stale()
        self._port = self._free_port()
        # 新进程重新探测端点（旧版本升级/降级后都不会卡在过期的选择上）
        self._endpoint = None
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log = open(self._log_path, "a", encoding="utf-8", errors="replace")
        self._log.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} start port={self._port} =====\n")
        self._log.flush()
        flags = subprocess.CREATE_NO_WINDOW if IS_WIN else 0
        logger.info(f"拉起 CrispASR Qwen3 服务：{c.exe_path} :{self._port} "
                    f"({c.gpu_backend}/{c.backend})")
        self._proc = subprocess.Popen(
            self._cmd(), cwd=str(Path(c.exe_path).parent),
            stdout=self._log, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, creationflags=flags)
        try:
            self._pid_path.write_text(str(self._proc.pid))
        except Exception:
            pass

        start_timeout = timeout or c.start_timeout
        deadline = time.monotonic() + start_timeout
        try:
            info = self._await_ready(deadline, start_timeout)
        except CrispAsrError:
            self.close(force=True)
            raise
        logger.info(f"Qwen3-ASR 服务就绪：{info.get('backend')} "
                    f"model={Path(c.model_path).name} port={self._port}")
        if c.warmup:
            self._warmup()
        return info

    def _await_ready(self, deadline: float, start_timeout: float = None) -> dict:
        """轮询 /health 直到 status=ok 且有 backend；任意可解码字典不算就绪。"""
        if start_timeout is None:
            start_timeout = float(getattr(self.cfg, "start_timeout", 0) or 0)
        last = None
        while True:
            if self._proc is not None and self._proc.poll() is not None:
                raise CrispAsrError(f"CrispASR 服务启动即退出 rc={self._proc.returncode}"
                                    f"（日志：{self._log_path}）")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                detail = f"；最后错误：{last}" if last is not None else ""
                raise CrispAsrError(f"CrispASR 服务 {start_timeout}s 内没就绪"
                                    f"（日志：{self._log_path}{detail}）")
            try:
                info = self._health(min(HEALTH_TIMEOUT, remaining))
                if self._health_ok(info):
                    return info
                last = "health 未报告 status=ok/backend"
            except CrispAsrError as ex:
                last = f"{ex.category}: {ex}"
            time.sleep(min(HEALTH_POLL_INTERVAL,
                           max(0.05, deadline - time.monotonic())))

    def _warmup(self):
        t0 = time.time()
        try:
            noise = (np.random.RandomState(0).randn(int(0.5 * self.cfg.sample_rate))
                     * 1e-3).astype(np.float32)
            # 直接走 _post_wav：request() 里 ensure() 可能正握着锁重入到这里
            self._post_wav(_wav_bytes(noise, self.cfg.sample_rate), 120)
        except Exception:
            logger.warning("Qwen3-ASR 预热失败（不影响后续请求）", exc_info=True)
        logger.info(f"Qwen3-ASR 预热完成 {time.time() - t0:.2f}s")

    def _alive(self):
        return self._proc is not None and self._proc.poll() is None

    def ensure(self):
        if not self._alive():
            logger.warning("CrispASR Qwen3 服务不在了，重新拉起")
            self.close(force=True)
            self.start()

    # ---------- HTTP ----------
    def _headers(self, extra=None) -> dict:
        headers = {"Accept": "application/json", "Connection": "close"}
        token = str(getattr(self.cfg, "api_key", "") or "").strip()
        if token:
            # 只发头，不写日志；异常消息里也不带 header
            headers["Authorization"] = f"Bearer {token}"
        if extra:
            headers.update(extra)
        return headers

    def _get(self, path: str, timeout: float = HEALTH_TIMEOUT) -> bytes:
        _, raw = self._http_exchange("GET", path, timeout=timeout)
        return raw

    def _health(self, timeout: float = HEALTH_TIMEOUT) -> dict:
        raw = self._get("/health", timeout)
        try:
            info = json.loads(raw.decode("utf-8"))
        except UnicodeDecodeError as ex:
            raise CrispAsrProtocolError(
                f"CrispASR /health 不是合法 UTF-8（{ex.reason} @ {ex.start}）") from ex
        except json.JSONDecodeError as ex:
            raise CrispAsrProtocolError("CrispASR /health 不是合法 JSON") from ex
        if not isinstance(info, dict):
            raise CrispAsrProtocolError("CrispASR /health 顶层不是对象")
        return info

    @staticmethod
    def _health_ok(info) -> bool:
        """status=ok 且 backend 非空才算就绪（v0.8.37 的 /health 契约）。"""
        if not isinstance(info, dict):
            return False
        status = info.get("status")
        if not isinstance(status, str) or status.strip().lower() != "ok":
            return False
        backend = info.get("backend")
        if isinstance(backend, str):
            return bool(backend.strip())
        return bool(backend)

    def _http_exchange(self, method: str, path: str, body: bytes = None,
                       timeout: float = HEALTH_TIMEOUT, headers=None):
        """一次 HTTP 交换：建连 1 s，其余（发送/等响应/读体）服从同一个硬期限。"""
        deadline = time.monotonic() + timeout
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CrispAsrTimeoutError("CrispASR 请求超时（结果不明）")
        conn = http.client.HTTPConnection(
            "127.0.0.1", self._port, timeout=min(CONNECT_TIMEOUT, remaining))
        try:
            try:
                conn.connect()
            except TimeoutError as ex:
                raise CrispAsrConnectError("连接 CrispASR 超时（未发出请求）") from ex
            except http.client.HTTPException as ex:
                raise CrispAsrConnectError(
                    f"连接 CrispASR 协议错误：{type(ex).__name__}") from ex
            except OSError as ex:      # ConnectionRefusedError 等
                raise CrispAsrConnectError(f"连不上 CrispASR 服务：{ex}") from ex

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CrispAsrTimeoutError("CrispASR 建连后已超过期限（结果不明）")
            try:
                conn.sock.settimeout(min(SEND_TIMEOUT, remaining))
                conn.request(method, path, body=body, headers=self._headers(headers))
            except TimeoutError as ex:
                raise CrispAsrTimeoutError("发送 CrispASR 请求超时（结果不明）") from ex
            except http.client.HTTPException as ex:
                # 请求体可能已部分发出，保守地当"结果不明"，不自动重发
                raise CrispAsrTimeoutError(
                    f"CrispASR 发送中断（结果不明）：{type(ex).__name__}") from ex
            except OSError as ex:
                # 建连已成功；写失败时服务端可能已收到一部分请求，结果不明
                raise CrispAsrTimeoutError(
                    f"CrispASR 发送中断（结果不明）：{ex}") from ex

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CrispAsrTimeoutError("CrispASR 等待响应超时（结果不明）")
            conn.sock.settimeout(max(0.05, remaining))
            try:
                resp = conn.getresponse()
            except TimeoutError as ex:
                raise CrispAsrTimeoutError("CrispASR 等待响应超时（结果不明）") from ex
            except http.client.HTTPException as ex:
                raise CrispAsrTimeoutError(
                    f"CrispASR 响应中断（结果不明）：{type(ex).__name__}") from ex
            except OSError as ex:
                raise CrispAsrTimeoutError(
                    f"CrispASR 响应中断（结果不明）：{ex}") from ex
            try:
                if not 200 <= resp.status < 300:
                    raise self._status_error(resp)
                return resp.status, self._read_limited(resp, deadline)
            finally:
                resp.close()
        finally:
            conn.close()

    @staticmethod
    def _status_error(resp):
        status = int(resp.status)
        reason = str(resp.reason or "").strip()
        if 300 <= status < 400:
            # 明确不跟随重定向：loopback 服务没有任何合法的 3xx 用途
            return CrispAsrProtocolError(
                f"HTTP {status}: CrispASR 返回重定向，客户端不跟随")
        if 400 <= status < 500:
            return CrispAsrPermanentError(status, f"HTTP {status} {reason}".strip())
        if 500 <= status < 600:
            return CrispAsrUnavailableError(status, f"HTTP {status} {reason}".strip())
        return CrispAsrProtocolError(f"HTTP {status}: 意外的响应状态")

    @staticmethod
    def _read_limited(resp, deadline: float) -> bytes:
        declared = resp.getheader("Content-Length")
        expected = None
        if declared is not None:
            try:
                expected = int(declared)
            except ValueError:
                raise CrispAsrProtocolError("CrispASR 响应 Content-Length 非法") from None
            if expected < 0 or expected > MAX_RESPONSE_BYTES:
                raise CrispAsrProtocolError(
                    f"CrispASR 响应声明 {expected} 字节，超过上限 "
                    f"{MAX_RESPONSE_BYTES}")
        chunks = []
        total = 0
        while True:
            if time.monotonic() > deadline:
                raise CrispAsrTimeoutError("CrispASR 响应超时（结果不明）")
            try:
                chunk = resp.read1(READ_CHUNK)
            except TimeoutError as ex:
                raise CrispAsrTimeoutError("CrispASR 响应超时（结果不明）") from ex
            except http.client.HTTPException as ex:
                raise CrispAsrTimeoutError(
                    f"CrispASR 响应中断（结果不明）：{type(ex).__name__}") from ex
            except OSError as ex:
                raise CrispAsrTimeoutError(
                    f"CrispASR 响应中断（结果不明）：{ex}") from ex
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_RESPONSE_BYTES:
                raise CrispAsrProtocolError(
                    f"CrispASR 响应超过上限 {MAX_RESPONSE_BYTES} 字节")
            chunks.append(chunk)
        if expected is not None and total < expected:
            raise CrispAsrTimeoutError(
                f"CrispASR 响应只收到 {total}/{expected} 字节（结果不明）")
        return b"".join(chunks)

    def _post_wav(self, wav: bytes, timeout: float) -> dict:
        """POST 一段 WAV：优先新端点，404/405/501 时回退旧 /inference。"""
        deadline = time.monotonic() + timeout
        path = self._endpoint or TRANSCRIPTIONS_PATH
        try:
            data = self._post_once(path, wav, deadline)
        except CrispAsrHTTPError as ex:
            if path == TRANSCRIPTIONS_PATH and ex.status in (404, 405, 501):
                logger.info(f"CrispASR {TRANSCRIPTIONS_PATH} 不可用"
                            f"（HTTP {ex.status}），回退 {LEGACY_INFERENCE_PATH}")
                path = LEGACY_INFERENCE_PATH
                data = self._post_once(path, wav, deadline)
            else:
                raise
        self._endpoint = path
        return data

    def _post_once(self, path: str, wav: bytes, deadline: float) -> dict:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CrispAsrTimeoutError("CrispASR 请求超时（结果不明）")
        boundary = "----crispasr" + uuid.uuid4().hex
        parts = []
        if path == TRANSCRIPTIONS_PATH:
            parts.append((f"--{boundary}\r\n"
                          'Content-Disposition: form-data; name="response_format"'
                          "\r\n\r\n"
                          "json\r\n").encode())
        parts.append((f"--{boundary}\r\n"
                      'Content-Disposition: form-data; name="file"; filename="audio.wav"'
                      "\r\n"
                      "Content-Type: audio/wav\r\n\r\n").encode())
        parts.append(wav)
        parts.append(f"\r\n--{boundary}--\r\n".encode())
        _, raw = self._http_exchange(
            "POST", path, body=b"".join(parts), timeout=max(0.05, remaining),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        return self._parse_transcription(raw, path)

    @staticmethod
    def _parse_transcription(raw: bytes, path: str) -> dict:
        try:
            data = json.loads(raw.decode("utf-8"))
        except UnicodeDecodeError as ex:
            if path != LEGACY_INFERENCE_PATH:
                raise CrispAsrProtocolError(
                    f"CrispASR 响应不是合法 UTF-8（{ex.reason} @ {ex.start}）") from ex
            # /inference 的 segments[].tokens[].text 是逐 token 的字节片段，byte-level BPE 会把
            # 一个汉字的 3 个 UTF-8 字节拆到相邻 token 里，响应体因此整体非法 UTF-8；
            # 顶层 text 与 /v1/audio/transcriptions 都不受影响。
            logger.warning("CrispASR /inference 响应含非法 UTF-8（token 片段），"
                           "按 replace 解析")
            try:
                data = json.loads(raw.decode("utf-8", "replace"))
            except json.JSONDecodeError as ex2:
                raise CrispAsrProtocolError("CrispASR 响应不是合法 JSON") from ex2
        except json.JSONDecodeError as ex:
            raise CrispAsrProtocolError("CrispASR 响应不是合法 JSON") from ex
        if not isinstance(data, dict):
            raise CrispAsrProtocolError("CrispASR 响应顶层不是对象")
        # 顶层 text 坏必须报错：不能靠"换个端点再试"把它吞掉
        if not isinstance(data.get("text"), str):
            raise CrispAsrProtocolError("CrispASR 响应缺少字符串顶层 text")
        return data

    def _probe_healthy(self) -> bool:
        """探测服务是否还在正常响应（卡死时 /health 也会超时）"""
        try:
            with self._lock:
                if not self._alive():
                    return False
                return self._health_ok(self._health(timeout=HEALTH_TIMEOUT))
        except CrispAsrError:
            return False

    def _restart_service(self) -> None:
        """重启 CrispASR 服务（进程卡死时的自愈手段）"""
        with self._lock:
            logger.warning("正在重启 CrispASR Qwen3 服务")
            self.close(force=True)
            self.start()

    def request(self, pcm, sr, timeout=None, retries=0):
        """向 CrispASR 发一次推理请求。

        默认 retries=0：POST 失败一律不自动重发——超时/响应中断可能已经消耗了
        服务端算力，4xx/协议错误重发也不会好。只有调用方显式给 retries 时，才对
        "建连失败（请求还没发出去）"和"503 暂时不可用"做有限退避（1/2/4 s，
        一次恢复周期最多三次）。失败原样抛给上层，由用户决定是否再试。

        服务进程真的死了（ensure() 发现 poll() 非空）仍会在下一次请求前重新拉起；
        连续两次超时则重启服务，避免卡死状态一直占着显存。
        """
        dur = len(pcm) / max(1, int(sr))
        limit = timeout or (60.0 + 8.0 * dur)
        wav = _wav_bytes(pcm, int(sr))
        retries = min(max(int(retries), 0), MAX_RETRIES)
        for attempt in range(retries + 1):
            try:
                with self._lock:
                    self.ensure()
                    t0 = time.monotonic()
                    data = self._post_wav(wav, limit)
                    total = time.monotonic() - t0
                self._consecutive_timeouts = 0
                text = data["text"].strip()
                return {
                    "text": text,
                    "audio_s": float(data.get("duration") or dur),
                    "segments": data.get("segments") or [],
                    "ms": {"total": round(total, 3)},
                }
            except CrispAsrError as ex:
                if isinstance(ex, CrispAsrTimeoutError):
                    self._consecutive_timeouts += 1
                else:
                    self._consecutive_timeouts = 0
                logger.warning(
                    f"CrispASR 请求失败（第 {attempt + 1} 次，"
                    f"{ex.category}: {ex}）")
                if attempt < retries and ex.retryable:
                    delay = RETRY_BACKOFF[min(attempt, len(RETRY_BACKOFF) - 1)]
                    if delay > 0:
                        time.sleep(delay)
                    continue
                # 重试用尽：连续超时说明服务卡死，重启它以便下次可用
                if self._consecutive_timeouts >= 2:
                    logger.warning("CrispASR 连续超时，重启服务以恢复可用状态")
                    try:
                        self._restart_service()
                    except Exception as ex2:
                        logger.error(f"重启 CrispASR 服务失败: {ex2}")
                raise
        raise CrispAsrError("CrispASR 重试循环异常结束")

    def close(self, force=False):
        proc, log = self._proc, self._log
        self._proc = None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except Exception:
                        proc.kill()
                        try:
                            proc.wait(timeout=3)
                        except Exception:
                            pass
            except Exception:
                pass
        if log is not None:
            try:
                log.close()
            except Exception:
                pass
        self._log = None
        try:
            self._pid_path.unlink()
        except Exception:
            pass
