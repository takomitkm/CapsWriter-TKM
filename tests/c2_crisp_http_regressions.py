# coding: utf-8
"""C2 定向回归：CrispASR HTTP 客户端的端点迁移、健康门禁、期限与错误分类。

全部用标准库在 127.0.0.1 上起假服务（http.server），不依赖 crispasr.exe。
先写夹具并跑出红灯，再驱动实现。

覆盖计划书 C 批 Crisp 部分：
  1. 优先 POST /v1/audio/transcriptions（multipart file + response_format=json），
     404 时回退 /inference；两路对同一段音频给出相同 text；顶层 text 坏必须报错。
  2. GET /health 必须 status=ok 且有 backend 才算就绪。
  3. connect 1 s、health <= 2 s、POST 服从共享硬期限；HTTP / 连接 / 超时分类分开。
  4. 默认不自动重发 POST；只有显式 retries 才对（连接失败、503）做 1/2/4 s 有限退避，
     一次恢复周期最多三次。
  5. 不跟随 redirect、响应有尺寸上限、日志不含音频 / 文本 / 密钥。
"""
import contextlib
import http.server
import io
import json
import sys
import threading
import time
import types
import wave
from email.parser import BytesParser
from email.policy import default as EMAIL_POLICY
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.server.engines.crispasr_qwen3 import server_client as sc  # noqa: E402

HEALTH = '/health'
TRANSCRIPTIONS = '/v1/audio/transcriptions'
INFERENCE = '/inference'


# ---------------------------------------------------------------------------
# 假 CrispASR 服务
# ---------------------------------------------------------------------------
def parse_multipart(content_type: str, body: bytes):
    fields = {}
    filename = ''
    audio = b''
    if not body or 'multipart/form-data' not in content_type:
        return fields, filename, audio
    raw = (b'Content-Type: ' + content_type.encode('latin-1') +
           b'\r\nMIME-Version: 1.0\r\n\r\n' + body)
    msg = BytesParser(policy=EMAIL_POLICY).parsebytes(raw)
    for part in msg.iter_parts():
        name = part.get_param('name', header='content-disposition')
        payload = part.get_payload(decode=True) or b''
        fname = part.get_filename()
        if fname:
            filename = fname
            audio = payload
        elif name:
            fields[name] = payload.decode('utf-8', 'replace')
    return fields, filename, audio


class Plan:
    """服务端行为脚本：每个路径可排队若干响应规格，用尽后回到默认。"""

    def __init__(self):
        self.scripts = {}
        self.counts = {}
        self.bodies = {}
        self.headers = {}
        self.text = 'DEFAULT_TEXT'

    def _default(self, path):
        if path == HEALTH:
            return {'json': {'status': 'ok', 'backend': 'qwen3'}}
        if path == TRANSCRIPTIONS:
            return {'json': {'text': self.text}}
        if path == INFERENCE:
            return {'json': {'text': self.text, 'backend': 'qwen3',
                             'duration': 1.0, 'segments': []}}
        return {'status': 404, 'json': {'error': 'not found'}}

    def peek_spec(self, path):
        queued = self.scripts.get(path)
        if queued:
            return queued[0]
        return self._default(path)

    def next_spec(self, path):
        queued = self.scripts.get(path)
        if queued:
            return queued.pop(0)
        return self._default(path)

    def record(self, path, headers, body):
        self.counts[path] = self.counts.get(path, 0) + 1
        self.headers[path] = {k.lower(): v for k, v in headers.items()}
        fields, filename, audio = parse_multipart(headers.get('Content-Type', ''), body)
        self.bodies.setdefault(path, []).append(
            {'fields': fields, 'filename': filename, 'file': audio})

    def reset(self):
        self.scripts.clear()
        self.counts.clear()
        self.bodies.clear()
        self.headers.clear()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'

    def log_message(self, *args):
        pass

    def do_GET(self):
        self._handle(read_body=False)

    def do_POST(self):
        self._handle(read_body=True)

    def _handle(self, read_body):
        plan = self.server.plan
        path = self.path.split('?', 1)[0]
        spec = plan.peek_spec(path)
        if spec.get('no_read'):
            read_body = False
        body = b''
        if read_body:
            try:
                length = int(self.headers.get('Content-Length') or 0)
            except ValueError:
                length = 0
            if length:
                body = self.rfile.read(length)
        plan.record(path, self.headers, body)
        spec = plan.next_spec(path)
        try:
            if spec.get('delay'):
                time.sleep(float(spec['delay']))
            if spec.get('close'):
                self.close_connection = True
                return
            if 'drip' in spec:
                self._send_stream(spec['drip'])
                return
            if 'flood' in spec:
                self._send_stream(spec['flood'])
                return
            payload = spec.get('body')
            if payload is None and 'json' in spec:
                payload = json.dumps(spec['json'], ensure_ascii=False).encode('utf-8')
            payload = payload or b''
            self.send_response(int(spec.get('status', 200)))
            self.send_header('Content-Type', spec.get('ctype', 'application/json'))
            declared = spec.get('declared_length', len(payload))
            self.send_header('Content-Length', str(declared))
            for key, value in (spec.get('headers') or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if 'truncate' in spec:
                self.wfile.write(payload[:int(spec['truncate'])])
                self.close_connection = True
                return
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True

    def _send_stream(self, spec):
        """无 Content-Length 的流式响应：drip=慢速滴字节，flood=超长响应。"""
        chunk = spec['chunk']
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        try:
            for _ in range(int(spec['count'])):
                self.wfile.write(chunk)
                self.wfile.flush()
                if spec.get('interval'):
                    time.sleep(float(spec['interval']))
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True


class FakeCrisp(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


@contextlib.contextmanager
def fake_server():
    srv = FakeCrisp(('127.0.0.1', 0), Handler)
    srv.plan = Plan()
    thread = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.02},
                              daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(2)


class FakeProc:
    pid = 424242

    def poll(self):
        return None

    def terminate(self):
        pass

    def kill(self):
        pass

    def wait(self, timeout=None):
        return 0


def make_client(port, api_key=''):
    cfg = types.SimpleNamespace(
        exe_path='crispasr.exe', model_path='model.gguf', backend='qwen3',
        language='zh', gpu_backend='cuda', sample_rate=16000, warmup=False,
        start_timeout=5, api_key=api_key)
    client = sc.CrispAsrServerClient(cfg)
    client._port = port
    client._proc = FakeProc()
    return client


def wav_bytes(samples=1600):
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b'\x01\x00' * samples)
    return buf.getvalue()


def pcm(samples=1600):
    return np.zeros(samples, dtype=np.float32)


class Recorder:
    def __init__(self):
        self.lines = []

    def _add(self, *args, **kwargs):
        self.lines.append(' '.join(str(a) for a in args))

    def debug(self, *args, **kwargs):
        self._add(*args, **kwargs)

    def info(self, *args, **kwargs):
        self._add(*args, **kwargs)

    def warning(self, *args, **kwargs):
        self._add(*args, **kwargs)

    def error(self, *args, **kwargs):
        self._add(*args, **kwargs)

    def text(self):
        return '\n'.join(self.lines)


@contextlib.contextmanager
def capture_logs():
    old = sc.logger
    recorder = Recorder()
    sc.logger = recorder
    try:
        yield recorder
    finally:
        sc.logger = old


def expect(exc_type, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except exc_type as ex:
        return ex
    except Exception as ex:  # noqa: BLE001 - 测试需要报告实际类型
        raise AssertionError(f'期望 {exc_type.__name__}，实际 {type(ex).__name__}: {ex}') from ex
    raise AssertionError(f'期望 {exc_type.__name__}，实际没有抛错')


def closed_port():
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


# ---------------------------------------------------------------------------
# 1. 健康门禁
# ---------------------------------------------------------------------------
def health_gate_case():
    with fake_server() as srv:
        plan = srv.plan
        client = make_client(srv.server_address[1])
        plan.scripts[HEALTH] = [
            {'status': 503, 'json': {'status': 'loading'}},
            {'json': {'status': 'ok', 'backend': 'qwen3'}},
        ]
        info = client._await_ready(time.monotonic() + 3.0)
        assert info.get('backend') == 'qwen3', info
        assert plan.counts.get(HEALTH) == 2, plan.counts

        assert client._health_ok({'status': 'ok', 'backend': 'qwen3'}) is True
        assert client._health_ok({'status': 'ok'}) is False          # 缺 backend
        assert client._health_ok({'status': 'ok', 'backend': ''}) is False
        assert client._health_ok({'status': 'ok', 'backend': '  '}) is False
        assert client._health_ok({'status': 'loading', 'backend': 'qwen3'}) is False
        assert client._health_ok({'backend': 'qwen3'}) is False

        # 任意可解码字典（无 status/backend）不得被当成就绪
        plan.reset()
        plan.scripts[HEALTH] = [{'json': {'foo': 'bar'}}] * 10
        expect(sc.CrispAsrError, client._await_ready, time.monotonic() + 0.4)
    print('C2_HEALTH_GATE_OK: 503 then valid 200; missing/blank backend rejected')


def health_payload_rejected_case():
    cases = [
        ('bad_json', {'body': b'not-json'}),
        ('bad_utf8', {'body': b'{"status":"ok","backend":"\xff"}'}),
        ('oversize', {'json': {'status': 'ok', 'backend': 'qwen3'},
                      'declared_length': sc.MAX_RESPONSE_BYTES + 1}),
    ]
    with fake_server() as srv:
        plan = srv.plan
        client = make_client(srv.server_address[1])
        for name, spec in cases:
            plan.reset()
            plan.scripts[HEALTH] = [spec]
            ex = expect(sc.CrispAsrProtocolError, client._health,
                        timeout=sc.HEALTH_TIMEOUT)
            assert ex.category == 'protocol', (name, ex.category)
            assert sc.MAX_RESPONSE_BYTES + 1 > sc.MAX_RESPONSE_BYTES
        assert client._probe_healthy() is True  # 默认合法 /health
        plan.scripts[HEALTH] = [{'json': {'status': 'ok'}}]
        assert client._probe_healthy() is False
    print('C2_HEALTH_PAYLOAD_OK: bad JSON / bad UTF-8 / oversize / wrong backend rejected')


def health_budget_case():
    assert 0 < sc.CONNECT_TIMEOUT <= 1.0, sc.CONNECT_TIMEOUT
    assert 0 < sc.HEALTH_TIMEOUT <= 2.0, sc.HEALTH_TIMEOUT
    with fake_server() as srv:
        plan = srv.plan
        client = make_client(srv.server_address[1])
        plan.scripts[HEALTH] = [{'delay': 0.8, 'json': {'status': 'ok', 'backend': 'qwen3'}}]
        t0 = time.monotonic()
        expect(sc.CrispAsrTimeoutError, client._health, timeout=0.3)
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, f'health 超时未被预算终结：{elapsed:.2f}s'

        plan.scripts[HEALTH] = [{'delay': 0.2, 'json': {'status': 'ok', 'backend': 'qwen3'}}]
        t0 = time.monotonic()
        info = client._health(timeout=sc.HEALTH_TIMEOUT)
        elapsed = time.monotonic() - t0
        assert info['status'] == 'ok'
        assert elapsed <= sc.HEALTH_TIMEOUT + 0.5, elapsed
    print('C2_HEALTH_BUDGET_OK: connect <=1s, health <=2s')


# ---------------------------------------------------------------------------
# 2. POST 错误分类
# ---------------------------------------------------------------------------
def post_error_classification_case():
    wav = wav_bytes()
    with fake_server() as srv:
        plan = srv.plan
        client = make_client(srv.server_address[1])

        plan.scripts[TRANSCRIPTIONS] = [{'status': 400, 'json': {'error': 'bad audio'}}]
        ex400 = expect(sc.CrispAsrPermanentError, client._post_wav, wav, 2.0)
        assert ex400.status == 400, ex400.status
        assert ex400.category == 'http_permanent'
        assert ex400.retryable is False

        plan.scripts[TRANSCRIPTIONS] = [{'status': 503, 'json': {'error': 'loading'}}]
        ex503 = expect(sc.CrispAsrUnavailableError, client._post_wav, wav, 2.0)
        assert ex503.status == 503, ex503.status
        assert ex503.category == 'http_unavailable'
        assert ex503.retryable is True

        plan.scripts[TRANSCRIPTIONS] = [{'delay': 0.6, 'json': {'text': 'late'}}]
        t0 = time.monotonic()
        ex_timeout = expect(sc.CrispAsrTimeoutError, client._post_wav, wav, 0.25)
        elapsed = time.monotonic() - t0
        assert ex_timeout.category == 'timeout'
        assert ex_timeout.retryable is False
        assert elapsed < 2.0, f'POST 超时未在预算内终结：{elapsed:.2f}s'

        assert len({type(ex400), type(ex503), type(ex_timeout)}) == 3
        assert ex400.category != ex503.category != ex_timeout.category

        plan.scripts[TRANSCRIPTIONS] = [{'json': {'result': 'no text'}}]
        expect(sc.CrispAsrProtocolError, client._post_wav, wav, 2.0)
        plan.scripts[TRANSCRIPTIONS] = [{'json': {'text': 42}}]
        expect(sc.CrispAsrProtocolError, client._post_wav, wav, 2.0)
        plan.scripts[TRANSCRIPTIONS] = [{'json': ['not', 'a', 'dict']}]
        expect(sc.CrispAsrProtocolError, client._post_wav, wav, 2.0)
        plan.scripts[TRANSCRIPTIONS] = [{'body': b'\xff\xfe\x00'}]
        expect(sc.CrispAsrProtocolError, client._post_wav, wav, 2.0)

    client = make_client(closed_port())
    ex_connect = expect(sc.CrispAsrConnectError, client._post_wav, wav, 0.5)
    assert ex_connect.category == 'connect'
    assert ex_connect.retryable is True
    assert isinstance(ex_connect, sc.CrispAsrError)
    print('C2_POST_CLASSIFY_OK: 400 / 503 / timeout / connect / protocol distinct')


# ---------------------------------------------------------------------------
# 3. 默认不自动重发 POST
# ---------------------------------------------------------------------------
def no_auto_resend_case():
    assert sc.RETRY_BACKOFF == (1.0, 2.0, 4.0), sc.RETRY_BACKOFF
    assert sc.MAX_RETRIES == 3, sc.MAX_RETRIES
    old = sc.RETRY_BACKOFF
    sc.RETRY_BACKOFF = (0.0, 0.0, 0.0)
    try:
        with fake_server() as srv:
            plan = srv.plan
            client = make_client(srv.server_address[1])

            cases = [
                ('400_default', [{'status': 400, 'json': {'error': 'bad'}}], 0,
                 sc.CrispAsrPermanentError, 1),
                ('400_explicit', [{'status': 400, 'json': {'error': 'bad'}}], 3,
                 sc.CrispAsrPermanentError, 1),
                ('503_default', [{'status': 503, 'json': {'error': 'busy'}}], 0,
                 sc.CrispAsrUnavailableError, 1),
                ('timeout_explicit', [{'delay': 1.2, 'json': {'text': 'late'}}], 3,
                 sc.CrispAsrTimeoutError, 1),
                ('protocol_explicit', [{'json': {'nope': True}}], 3,
                 sc.CrispAsrProtocolError, 1),
            ]
            for name, specs, retries, exc_type, expected in cases:
                plan.reset()
                plan.scripts[TRANSCRIPTIONS] = list(specs)
                per_attempt = 0.5 if name == 'timeout_explicit' else 2.0
                expect(exc_type, client.request, pcm(), 16000, timeout=per_attempt,
                       retries=retries)
                got = plan.counts.get(TRANSCRIPTIONS, 0)
                assert got == expected, f'{name}: POST 次数 {got} != {expected}'

            for retries, expected in ((1, 2), (3, 4), (99, 4)):
                plan.reset()
                plan.scripts[TRANSCRIPTIONS] = [
                    {'status': 503, 'json': {'error': 'busy'}} for _ in range(expected)
                ]
                expect(sc.CrispAsrUnavailableError, client.request, pcm(), 16000,
                       timeout=2.0, retries=retries)
    finally:
        sc.RETRY_BACKOFF = old
    print('C2_NO_AUTO_RESEND_OK: POST sent once by default; 503-only bounded retry')


# ---------------------------------------------------------------------------
# 4. 期限终结：不读请求 / 延迟 header / 慢速 body / 主动关闭 / 截断
# ---------------------------------------------------------------------------
def budget_termination_case():
    cases = [
        ('no_read', {'no_read': True, 'delay': 1.0, 'close': True},
         wav_bytes(samples=2_000_000)),
        ('delay_header', {'delay': 0.7}, wav_bytes()),
        ('slow_body', {'drip': {'chunk': b'x', 'interval': 0.05, 'count': 80}},
         wav_bytes()),
        ('active_close', {'close': True}, wav_bytes()),
        ('truncated', {'json': {'text': 'x'}, 'declared_length': 500, 'truncate': 5},
         wav_bytes()),
    ]
    for name, spec, wav in cases:
        # 每个用例一台独立服务：被客户端放弃的请求仍在服务端线程里跑，
        # 共用一台会让它的 next_spec() 抢走下一个用例排的响应脚本。
        with fake_server() as case_srv:
            case_plan = case_srv.plan
            case_client = make_client(case_srv.server_address[1])
            case_plan.scripts[TRANSCRIPTIONS] = [spec]
            t0 = time.monotonic()
            try:
                expect(sc.CrispAsrError, case_client._post_wav, wav, 0.3)
            except AssertionError as ex:
                raise AssertionError(f'{name}: {ex}') from ex
            elapsed = time.monotonic() - t0
            assert elapsed < 2.5, f'{name} 未在预算内终结：{elapsed:.2f}s'
    print('C2_BUDGET_TERMINATION_OK: no-read / delayed headers / slow body / early close bounded')


# ---------------------------------------------------------------------------
# 5. 端点等价与回退
# ---------------------------------------------------------------------------
def endpoint_equivalence_case():
    """v0.8.37 的两条路由返回同一份 text：

    - /v1/audio/transcriptions?response_format=json → {"text": ...}
      （examples/cli/crispasr_server.cpp 的 json 分支）
    - /inference → {"backend","duration","segments":[...],"text": ...}
      （examples/cli/crispasr_output.cpp 的 crispasr_segments_to_native_json）
    夹具让两路共用同一个“后端”函数，比较客户端归一化后的 text。
    """
    text = 'EQUIV_TEXT_7c1d'
    with fake_server() as srv:
        plan = srv.plan
        plan.text = text
        wav = wav_bytes()
        client = make_client(srv.server_address[1])

        client._endpoint = sc.TRANSCRIPTIONS_PATH
        r_new = client._post_wav(wav, 2.0)
        assert r_new['text'] == text, r_new
        body = plan.bodies[TRANSCRIPTIONS][0]
        assert body['fields'].get('response_format') == 'json', body['fields']
        assert body['file'] == wav, '新端点的 file 部分必须逐字节等于 WAV'
        assert body['filename'] == 'audio.wav', body['filename']

        client._endpoint = sc.LEGACY_INFERENCE_PATH
        r_old = client._post_wav(wav, 2.0)
        assert r_old['text'] == text, r_old
        assert plan.bodies[INFERENCE][0]['file'] == wav
        assert r_new['text'] == r_old['text']

        # 默认先走新端点，成功后记住它，第二次不再碰 /inference
        plan.reset()
        fresh = make_client(srv.server_address[1])
        assert fresh._post_wav(wav, 2.0)['text'] == text
        assert fresh._endpoint == sc.TRANSCRIPTIONS_PATH
        assert fresh._post_wav(wav, 2.0)['text'] == text
        assert plan.counts.get(TRANSCRIPTIONS) == 2, plan.counts
        assert plan.counts.get(INFERENCE, 0) == 0, plan.counts

        # 404 → 兼容回退 /inference，并记住旧端点
        plan.reset()
        plan.scripts[TRANSCRIPTIONS] = [{'status': 404, 'json': {'error': 'not found'}}]
        fallback = make_client(srv.server_address[1])
        assert fallback._post_wav(wav, 2.0)['text'] == text
        assert fallback._endpoint == sc.LEGACY_INFERENCE_PATH
        assert plan.counts.get(TRANSCRIPTIONS) == 1
        assert plan.counts.get(INFERENCE) == 1
        assert fallback._post_wav(wav, 2.0)['text'] == text
        assert plan.counts.get(TRANSCRIPTIONS) == 1, '回退后不应再打新端点'
        assert plan.counts.get(INFERENCE) == 2

        # 新端点 200 但顶层 text 坏：必须报错，不能静默换 /inference
        plan.reset()
        plan.scripts[TRANSCRIPTIONS] = [{'json': {'result': 'missing text'}}]
        strict = make_client(srv.server_address[1])
        expect(sc.CrispAsrProtocolError, strict._post_wav, wav, 2.0)
        assert plan.counts.get(INFERENCE, 0) == 0, '顶层 text 坏不得回退旧端点'

        # 503 是暂时不可用，不是版本不兼容：不得回退
        plan.reset()
        plan.scripts[TRANSCRIPTIONS] = [{'status': 503, 'json': {'error': 'busy'}}]
        busy = make_client(srv.server_address[1])
        expect(sc.CrispAsrUnavailableError, busy._post_wav, wav, 2.0)
        assert plan.counts.get(INFERENCE, 0) == 0

        # 兼容旧 /inference：segments[].tokens[].text 的逐 token 字节可能整体非法 UTF-8，
        # 但顶层 text 合法时仍要能解析（旧行为，不能被新端点迁移带走）
        plan.reset()
        plan.scripts[INFERENCE] = [{
            'body': b'{"text":"ok","segments":[{"tokens":[{"text":"\xff"}]}]}',
        }]
        legacy_tol = make_client(srv.server_address[1])
        legacy_tol._endpoint = sc.LEGACY_INFERENCE_PATH
        assert legacy_tol._post_wav(wav, 2.0)['text'] == 'ok'
    print('C2_ENDPOINT_EQUIV_OK: transcriptions/inference same text; 404-only fallback')


# ---------------------------------------------------------------------------
# 6. redirect / 响应尺寸
# ---------------------------------------------------------------------------
def redirect_forbidden_case():
    with fake_server() as srv:
        plan = srv.plan
        port = srv.server_address[1]
        client = make_client(port)
        plan.scripts[HEALTH] = [{
            'status': 302, 'body': b'',
            'headers': {'Location': f'http://127.0.0.1:{port}/redirected'},
        }]
        expect(sc.CrispAsrError, client._health, timeout=2.0)
        assert plan.counts.get('/redirected', 0) == 0, '客户端跟随了 redirect'

        plan.reset()
        plan.scripts[TRANSCRIPTIONS] = [{
            'status': 307, 'body': b'',
            'headers': {'Location': f'http://127.0.0.1:{port}/redirected'},
        }]
        expect(sc.CrispAsrError, client._post_wav, wav_bytes(), 2.0)
        assert plan.counts.get('/redirected', 0) == 0
    print('C2_NO_REDIRECT_OK: 3xx raises and Location never fetched')


def response_size_cap_case():
    assert 0 < sc.MAX_RESPONSE_BYTES <= 16 * 1024 * 1024, sc.MAX_RESPONSE_BYTES
    with fake_server() as srv:
        plan = srv.plan
        client = make_client(srv.server_address[1])
        plan.scripts[HEALTH] = [{'json': {}, 'declared_length': sc.MAX_RESPONSE_BYTES + 1}]
        expect(sc.CrispAsrProtocolError, client._health, timeout=sc.HEALTH_TIMEOUT)

        plan.reset()
        plan.scripts[HEALTH] = [{
            'flood': {'chunk': b'x' * 65536, 'count': sc.MAX_RESPONSE_BYTES // 65536 + 4},
        }]
        expect(sc.CrispAsrProtocolError, client._health, timeout=5.0)

        plan.reset()
        plan.scripts[TRANSCRIPTIONS] = [{'json': {'text': 'x'},
                                         'declared_length': sc.MAX_RESPONSE_BYTES + 1}]
        expect(sc.CrispAsrProtocolError, client._post_wav, wav_bytes(), 2.0)
    print('C2_RESPONSE_CAP_OK: declared and streamed oversize responses rejected')


# ---------------------------------------------------------------------------
# 7. 日志卫生
# ---------------------------------------------------------------------------
def log_hygiene_case():
    secret_text = 'LEAK_TEXT_5e2b'
    secret_key = 'sk-LEAK_KEY_91af'
    with fake_server() as srv:
        plan = srv.plan
        plan.text = secret_text
        client = make_client(srv.server_address[1], api_key=secret_key)
        with capture_logs() as rec:
            assert client.request(pcm(), 16000, timeout=2.0)['text'] == secret_text
            plan.scripts[TRANSCRIPTIONS] = [{'status': 400, 'json': {'error': secret_key}}]
            expect(sc.CrispAsrPermanentError, client.request, pcm(), 16000, timeout=2.0)
            plan.scripts[TRANSCRIPTIONS] = [{'status': 503, 'json': {'error': secret_text}}]
            expect(sc.CrispAsrUnavailableError, client.request, pcm(), 16000, timeout=2.0)
            plan.scripts[TRANSCRIPTIONS] = [{'json': {'text': 42, 'leak': secret_key}}]
            expect(sc.CrispAsrProtocolError, client.request, pcm(), 16000, timeout=2.0)
        logged = rec.text()
        assert secret_key not in logged, '日志泄露了密钥'
        assert secret_text not in logged, '日志泄露了识别文本'
        assert 'RIFF' not in logged, '日志泄露了音频字节'
        assert plan.headers[TRANSCRIPTIONS]['authorization'] == f'Bearer {secret_key}'
    print('C2_LOG_HYGIENE_OK: no audio, transcript, or api key in logs')


if __name__ == '__main__':
    health_gate_case()
    health_payload_rejected_case()
    health_budget_case()
    post_error_classification_case()
    no_auto_resend_case()
    budget_termination_case()
    endpoint_equivalence_case()
    redirect_forbidden_case()
    response_size_cap_case()
    log_hygiene_case()
    print('ALL_C2_TESTS_OK')
