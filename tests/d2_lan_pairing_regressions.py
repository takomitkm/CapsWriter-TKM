# coding: utf-8
"""D2 LAN v2 定向回归：版本/认证、seq、单活动任务、终态幂等、取消、15s 硬上限、WSS 指纹。

只覆盖 PC 端 v2 协议层（真实 loopback WebSocket），不加载识别模型：
- 用注入的 submit_task 收集 Task，直接调用 deliver_result 注入识别结果；
- 15s 硬上限用加速时钟（clock 可注入）在毫秒级内触发；
- WSS 用内嵌的自签测试证书（仅测试用，生产证书由用户配置）。

运行：
    uv run --no-project --python 3.12 --with rich --with pyyaml --with colorama \
        --with numpy --with websockets python tests/d2_lan_pairing_regressions.py
"""
import asyncio
import hashlib
import json
import ssl
import sys
import tempfile
import time
import uuid
from pathlib import Path

import websockets
from websockets.exceptions import ConnectionClosed

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.server.connection.v2_asr import (  # noqa: E402
    PROTOCOL,
    V2AsrEndpoint,
    V2CertChanged,
    V2Settings,
    cert_fingerprint,
)
from core.server.schema import Result, Task  # noqa: E402

TOKEN = 'test-pairing-token-0123456789abcdef'
CHUNK = b'\x00\x00\x80\x3f' * 1600   # 0.1s @16k f32le (value 1.0)


# ---------------------------------------------------------------------------
# 测试证书：自签，仅测试用；生产必须用用户自己的证书 + 指纹配对。
# ---------------------------------------------------------------------------
TEST_CERT = """-----BEGIN CERTIFICATE-----
MIIDNzCCAh+gAwIBAgIUdEv8BXh9tm+NAEsaueahahASHmkwDQYJKoZIhvcNAQEL
BQAwHTEbMBkGA1UEAwwSY2Fwc3dyaXRlci12Mi10ZXN0MB4XDTI2MTIwMjA5NDA0
NVoXDTM2MTEyOTA5NDA0NVowHTEbMBkGA1UEAwwSY2Fwc3dyaXRlci12Mi10ZXN0
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEA10zQ2qOqknXynuY7P7Q1
KWqYmczhOtYHrEiSGssEw5xV3rUTS2b5+UxmD9/XwzJzUX0zNm/Ukuw7xQ+r4Zv9
v1s8kdnBn/1Hpb+WFDbGiiXA7crFAQTxiuxS9M0/eRvNd3kn3gf1IW2nmwu1fGpE
wbkxvbz9PMCwveEVpTn+w7psTVTilLQsTOaN+Km+1ezP+aalOyUU87bUSciBT0nO
a1hzz/7dLi5Wj6k1alqKZvBQfYx4TixLTt41mvchb8SBJBhcgDSNAO9XDwATVJdc
HxvXpR+ArzjAI6bprn6GAfQmtSJqi0eEJ6Yh4f3Kq2lYtR8GA5U05vxbTQiirtBO
FQIDAQABo28wbTAdBgNVHQ4EFgQUgMTc1mxp3XQS36eZ0YlP3Z29K94wHwYDVR0j
BBgwFoAUgMTc1mxp3XQS36eZ0YlP3Z29K94wDwYDVR0TAQH/BAUwAwEB/zAaBgNV
HREEEzARhwR/AAABgglsb2NhbGhvc3QwDQYJKoZIhvcNAQELBQADggEBAB7uvb8v
yk1Dr9fnV+Ayp0aH8tqPoiw3YIGIBPTSqotI40EDeF+dx2w1YglBb0JA1P6xdMcq
GpQcTKwE3L2vcYzTiE+zBuw8/iJW3y0KcLeONsGmktyKiQ0YjSB8FgNigANgMAGc
KAtjOzaabIROSDoH9Hnu3BMPV4E+g19oTnTqL1Pl6y0SU0++ZpOjTejYR2ENEP1t
zVfP/lDchQnCE/vrXKAdPZ0lGFhYxFcT9lZQD3M6GDpJFfnAUv1WJVH/a4D8UyXf
OOxAr+m3LBsLulcrDv7cyQt4TaDRM0/CO9MNt+DQ8sbbCqL7/Bf5OrqHfnr74DXb
h90iZ9bVYpDoWmM=
-----END CERTIFICATE-----
"""

TEST_KEY = """-----BEGIN PRIVATE KEY-----
MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgwggSkAgEAAoIBAQDXTNDao6qSdfKe
5js/tDUpapiZzOE61gesSJIaywTDnFXetRNLZvn5TGYP39fDMnNRfTM2b9SS7DvF
D6vhm/2/WzyR2cGf/Uelv5YUNsaKJcDtysUBBPGK7FL0zT95G813eSfeB/Uhbaeb
C7V8akTBuTG9vP08wLC94RWlOf7DumxNVOKUtCxM5o34qb7V7M/5pqU7JRTzttRJ
yIFPSc5rWHPP/t0uLlaPqTVqWopm8FB9jHhOLEtO3jWa9yFvxIEkGFyANI0A71cP
ABNUl1wfG9elH4CvOMAjpumufoYB9Ca1ImqLR4QnpiHh/cqraVi1HwYDlTTm/FtN
CKKu0E4VAgMBAAECggEANIHAYcIOhF+NhyEhC/04BdzAUKn9t+qgvmyIbU5b4BTN
gF3q0bXQevMd5PszVKCGLTZ6eek2D4rbXMjgo0n2zWdD01Im/Yy4n3yk7lMZgnGI
prWP7Bq3iaju5lL0CuYz6tI6XdTU/I0Qlih531jPYet3bQ2dOObJc9VkAQKu1i67
G0PxYTlOswpOFDPbeV0s+AxXeSomkwUE1gKaVVBAXnVlWwobbZSL64VhED4qBcuP
OIs3SRL/v1hRScrzi7RtMsx+Ey60g/Y4/PP6+3eYP+cRFVPIN2Y6SP2+8hAxKcDd
xUzuDhzJ/ptu3aNEPfyaEM7jOoCCUrBxTwrmCkW1lQKBgQD7JQj9z3RuX9VAcpeg
hDkHg8shZ4B/ulWmmHRMNR3yi5sSaBFi3R4aiGmkpvoSpNu1/942567JS8I5oxff
7PWVzV4l2apbBGI7Aalhu3MWRwxM9Wqj6CX3l9ZWVZEMylTq3aVocn/AY33r60SO
/7kunh9IqoaOStHX8ne/q5vP3wKBgQDbdmDt/l7lbzjIaganyifmrk//lQW69R8g
agOezMSJxoAutIN8Vv14dZ3ld5zZA5zgQmklD8UCvEPXKMzc6eDT7y6s3IEy0yKp
SZAp8WLfMu+rCM+yvv5h/FV0KlDfGjbbxN2FYzrcfXuvFVR40c+nLRpsZEHgRKMG
cf7buNeQiwKBgQDXzhQy3SAkdA7wKUfns5a5wWM8Wg8OMpTE6f4NOht4vsPLBkfi
VzU2AYAd7ym1+Zmeg7Z0IZOM/59vHZk3XwwM5IMBLU/4lATAxYXCKGwVeYm1W7F+
FM8DOaMBXtecUQS1KS6oWLM0I4ohvnGUG2QKDe+95mJnRR2aXYzO0+y4qwKBgAiM
lwAObbHwYDzmbHXy2RUSa0lgi8WZsOm5V4TDI1Deq7WmEI0yclNT+Z+rxi9qBZ1y
2Ne5won1vYrPKxPcBIcdBSt0t4+8S9heZkBMB/b76/w0rqqe6Bf3FXkeAOKACe0L
wTlmAS//r2bFpPHD8pvnlOTuDubmpZclr7DthXA7AoGBAJ/1ln2UQKJzIjZ84oTK
ILhFg7m4U5zSyfuk5R6Y+vkkKJ6U5n8j2tgQnGSkByKst1msyU1ZnhvCZHRtpmhS
f//i2zAWt30u6kCzel8inSGWZ8exFzBRLNkIMsyfNNdPX3N8cltv0qfdtlqKLXGT
qDW5MINDRA9FLCoL/cbiDN8J
-----END PRIVATE KEY-----
"""


def make_settings(**overrides):
    values = dict(
        enabled=True,
        addr='127.0.0.1',
        port=0,
        pairing_token=TOKEN,
        allow_insecure_loopback=True,
        result_timeout_seconds=5.0,
        metadata={
            'engine': 'qwen_asr',
            'model_type': 'qwen_asr',
            'backend': 'local',
            'language': 'auto',
        },
    )
    values.update(overrides)
    return V2Settings(**values)


class Harness:
    def __init__(self, clock=None, **settings):
        self.tasks = []
        self.endpoint = V2AsrEndpoint(
            make_settings(**settings),
            submit_task=self.tasks.append,
            clock=clock,
        )
        self.server = None
        self.port = None
        self._tmp = None

    async def __aenter__(self):
        self.server = await websockets.serve(
            self.endpoint.handle,
            '127.0.0.1',
            0,
            subprotocols=[PROTOCOL],
            max_size=None,
        )
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()

    @property
    def uri(self):
        return f'ws://127.0.0.1:{self.port}/v2/asr'

    async def connect(self, subprotocols=(PROTOCOL,), headers=None):
        return websockets.connect(
            self.uri,
            subprotocols=list(subprotocols),
            additional_headers=headers,
        )


async def recv_json(ws, timeout=2.0):
    raw = await asyncio.wait_for(ws.recv(), timeout)
    assert isinstance(raw, str), f'expected text frame, got {type(raw)}'
    return json.loads(raw)


async def expect_no_frame(ws, timeout=0.15):
    try:
        raw = await asyncio.wait_for(ws.recv(), timeout)
    except asyncio.TimeoutError:
        return
    raise AssertionError(f'expected no frame, got {raw!r}')


async def expect_closed(ws, timeout=2.0):
    await asyncio.wait_for(ws.wait_closed(), timeout)
    return ws.close_code


async def do_auth(ws, token=TOKEN):
    await ws.send(json.dumps({'type': 'auth', 'protocol': PROTOCOL, 'token': token}))
    frame = await recv_json(ws)
    assert frame['type'] == 'auth_ok', frame
    return frame


async def do_start(ws, task_id=None, language='auto'):
    task_id = task_id or str(uuid.uuid4())
    await ws.send(json.dumps({
        'type': 'start',
        'id': task_id,
        'source': 'mic',
        'pcm': 'f32le',
        'sample_rate': 16000,
        'channels': 1,
        'language': language,
    }))
    ack = await recv_json(ws)
    assert ack['type'] == 'start_ack', ack
    assert ack['id'] == task_id, ack
    return task_id, ack


async def do_chunk(ws, task_id, seq, data=CHUNK):
    import base64
    await ws.send(json.dumps({
        'type': 'chunk',
        'id': task_id,
        'seq': seq,
        'data': base64.b64encode(data).decode('ascii'),
    }))


async def do_end(ws, task_id, seq):
    await ws.send(json.dumps({'type': 'end', 'id': task_id, 'seq': seq}))


def make_result(task, text='测试文本', status='ok', code='', is_final=True):
    return Result(
        task_id=task.task_id,
        socket_id=task.socket_id,
        type='mic',
        duration=len(task.data) / 4 / 16000,
        time_start=task.time_start,
        time_submit=task.time_submit,
        time_complete=time.time(),
        text=text,
        status=status,
        code=code,
        is_final=is_final,
    )


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------
async def case_version_rejected():
    """版本协商失败必须拒绝：握手直接被拒，或握手后立即以 unsupported_version 关闭。"""
    async with Harness() as h:
        try:
            async with await h.connect(subprotocols=['capswriter-asr.v0']) as ws:
                frame = await recv_json(ws)
                assert frame['type'] == 'error' and frame['code'] == 'unsupported_version', frame
                assert await expect_closed(ws) == 4400
        except Exception as e:  # noqa: BLE001 - 服务端握手直接拒绝
            assert type(e).__name__ in {'InvalidStatus', 'InvalidStatusCode',
                                        'InvalidHandshake', 'WebSocketException'}, e
    print('D2_VERSION_REJECT_OK')


async def case_unauthenticated():
    async with Harness() as h:
        async with await h.connect() as ws:
            task_id = str(uuid.uuid4())
            await ws.send(json.dumps({
                'type': 'start', 'id': task_id, 'source': 'mic',
                'pcm': 'f32le', 'sample_rate': 16000, 'channels': 1,
            }))
            frame = await recv_json(ws)
            assert frame['type'] == 'error' and frame['code'] == 'unauthenticated', frame
            assert await expect_closed(ws) == 4401
    print('D2_UNAUTHENTICATED_OK')


async def case_bad_token():
    async with Harness() as h:
        async with await h.connect() as ws:
            await ws.send(json.dumps({'type': 'auth', 'protocol': PROTOCOL, 'token': 'wrong'}))
            frame = await recv_json(ws)
            assert frame['type'] == 'error' and frame['code'] == 'auth_failed', frame
            assert await expect_closed(ws) == 4401
    print('D2_BAD_TOKEN_OK')


async def case_header_auth():
    async with Harness() as h:
        headers = {'Authorization': f'Bearer {TOKEN}'}
        async with await h.connect(headers=headers) as ws:
            task_id, ack = await do_start(ws)
            assert ack['protocol'] == PROTOCOL
            assert ack['engine']['model_type'] == 'qwen_asr', ack
            assert ack['limits']['result_timeout_seconds'] == 5.0, ack
            await ws.send(json.dumps({'type': 'cancel', 'id': task_id}))
            final = await recv_json(ws)
            assert final['type'] == 'final' and final['status'] == 'cancelled', final
    print('D2_HEADER_AUTH_OK')


async def case_happy_path():
    async with Harness() as h:
        async with await h.connect() as ws:
            await do_auth(ws)
            task_id, _ = await do_start(ws)

            await do_chunk(ws, task_id, 1)
            partial = await recv_json(ws)
            assert partial['type'] == 'partial' and partial['id'] == task_id, partial
            assert partial['received_ms'] == 100, partial
            assert 'text' not in partial, 'partial must only carry progress, never text'

            await do_chunk(ws, task_id, 2)
            partial = await recv_json(ws)
            assert partial['received_ms'] == 200, partial

            await do_end(ws, task_id, 3)
            end_ack = await recv_json(ws)
            assert end_ack['type'] == 'end_ack' and end_ack['id'] == task_id, end_ack
            assert len(h.tasks) == 1, h.tasks
            task = h.tasks[0]
            assert isinstance(task, Task)
            assert task.task_id == task_id and task.is_final and task.type == 'mic'
            assert task.samplerate == 16000 and len(task.data) == len(CHUNK) * 2
            assert task.redact is True, 'v2 tasks must not leak transcripts into logs'

            await h.endpoint.deliver_result(make_result(task, text='你好世界'))
            final = await recv_json(ws)
            assert final['type'] == 'final' and final['id'] == task_id, final
            assert final['status'] == 'ok' and final['text'] == '你好世界', final

            # 同 id 终态只一帧：迟到/重复结果必须忽略
            await h.endpoint.deliver_result(make_result(task, text='重复'))
            await expect_no_frame(ws)

            # 无透明重放：同连接同 id 不能再 start
            await ws.send(json.dumps({
                'type': 'start', 'id': task_id, 'source': 'mic',
                'pcm': 'f32le', 'sample_rate': 16000, 'channels': 1,
            }))
            dup = await recv_json(ws)
            assert dup['type'] == 'error' and dup['code'] == 'duplicate_task', dup
    print('D2_HAPPY_PATH_OK')


async def case_seq_out_of_order():
    async with Harness() as h:
        async with await h.connect() as ws:
            await do_auth(ws)
            task_id, _ = await do_start(ws)
            await do_chunk(ws, task_id, 2)
            frame = await recv_json(ws)
            assert frame['type'] == 'error' and frame['code'] == 'bad_seq', frame
            assert await expect_closed(ws) == 4402
    print('D2_SEQ_ORDER_OK')


async def case_seq_duplicate():
    async with Harness() as h:
        async with await h.connect() as ws:
            await do_auth(ws)
            task_id, _ = await do_start(ws)
            await do_chunk(ws, task_id, 1)
            assert (await recv_json(ws))['type'] == 'partial'
            await do_chunk(ws, task_id, 1)
            frame = await recv_json(ws)
            assert frame['type'] == 'error' and frame['code'] == 'bad_seq', frame
            assert await expect_closed(ws) == 4402
    print('D2_SEQ_DUPLICATE_OK')


async def case_second_active_rejected_then_cancel():
    async with Harness() as h:
        async with await h.connect() as ws:
            await do_auth(ws)
            first, _ = await do_start(ws)
            await do_chunk(ws, first, 1)
            assert (await recv_json(ws))['type'] == 'partial'

            second = str(uuid.uuid4())
            await ws.send(json.dumps({
                'type': 'start', 'id': second, 'source': 'mic',
                'pcm': 'f32le', 'sample_rate': 16000, 'channels': 1,
            }))
            frame = await recv_json(ws)
            assert frame['type'] == 'error' and frame['code'] == 'task_in_progress', frame

            await ws.send(json.dumps({'type': 'cancel', 'id': first}))
            final = await recv_json(ws)
            assert final['type'] == 'final' and final['id'] == first, final
            assert final['status'] == 'cancelled', final

            # cancel 之后新任务可成功
            _, ack = await do_start(ws, task_id=second)
            assert ack['id'] == second
            await do_chunk(ws, second, 1)
            assert (await recv_json(ws))['type'] == 'partial'
            await do_end(ws, second, 2)
            assert (await recv_json(ws))['type'] == 'end_ack'
            task = h.tasks[-1]
            await h.endpoint.deliver_result(make_result(task, text='新任务'))
            final = await recv_json(ws)
            assert final['status'] == 'ok' and final['text'] == '新任务', final
    print('D2_SINGLE_ACTIVE_CANCEL_OK')


async def case_empty_end_no_input():
    async with Harness() as h:
        async with await h.connect() as ws:
            await do_auth(ws)
            task_id, _ = await do_start(ws)
            await do_end(ws, task_id, 1)
            final = await recv_json(ws)
            assert final['type'] == 'final' and final['status'] == 'no_input', final
            assert final['text'] == '', final
            assert h.tasks == [], 'empty audio must not be submitted to pipeline'
    print('D2_EMPTY_NO_INPUT_OK')


async def case_result_timeout_hard_limit():
    # clock 加速 200x：配置 15s 在 ~75ms 后到期
    start = time.monotonic()
    async with Harness(clock=lambda: time.monotonic() * 200.0,
                       result_timeout_seconds=15.0) as h:
        async with await h.connect() as ws:
            await do_auth(ws)
            task_id, _ = await do_start(ws)
            await do_chunk(ws, task_id, 1)
            assert (await recv_json(ws))['type'] == 'partial'
            await do_end(ws, task_id, 2)
            assert (await recv_json(ws))['type'] == 'end_ack'

            final = await recv_json(ws, timeout=2.0)
            assert final['type'] == 'final' and final['id'] == task_id, final
            assert final['status'] == 'timeout' and final['code'] == 'timeout', final
            elapsed = time.monotonic() - start
            assert elapsed < 1.0, f'hard limit should fire fast with injected clock, took {elapsed:.3f}s'

            # 超时终态之后迟到结果必须忽略
            await h.endpoint.deliver_result(make_result(h.tasks[0], text='迟到'))
            await expect_no_frame(ws)
    print('D2_RESULT_TIMEOUT_OK')


async def case_cert_fingerprint_and_repair():
    tmp = tempfile.TemporaryDirectory()
    cert = Path(tmp.name) / 'cert.pem'
    key = Path(tmp.name) / 'key.pem'
    cert.write_text(TEST_CERT, encoding='utf-8')
    key.write_text(TEST_KEY, encoding='utf-8')
    fp = cert_fingerprint(str(cert))
    assert len(fp) == 64 and fp == fp.lower(), fp

    settings = make_settings(certfile=str(cert), keyfile=str(key),
                             allow_insecure_loopback=False, pairing_cert_fp=fp)
    settings.validate()

    changed = make_settings(certfile=str(cert), keyfile=str(key),
                            allow_insecure_loopback=False,
                            pairing_cert_fp='00' * 32)
    try:
        changed.validate()
    except V2CertChanged:
        pass
    else:
        raise AssertionError('certificate change must require re-pairing')

    # 真实 WSS：客户端按指纹校验服务端证书
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert), str(key))
    client_ctx = ssl._create_unverified_context()
    endpoint = V2AsrEndpoint(settings, submit_task=lambda task: None)
    server = await websockets.serve(
        endpoint.handle, '127.0.0.1', 0, ssl=ctx,
        subprotocols=[PROTOCOL], max_size=None,
    )
    try:
        port = server.sockets[0].getsockname()[1]
        async with await websockets.connect(
            f'wss://127.0.0.1:{port}/v2/asr',
            ssl=client_ctx,
            subprotocols=[PROTOCOL],
        ) as ws:
            ssl_obj = ws.transport.get_extra_info('ssl_object')
            actual = hashlib.sha256(ssl_obj.getpeercert(binary_form=True)).hexdigest()
            assert actual == fp, (actual, fp)
            await do_auth(ws)
            _, ack = await do_start(ws)
            assert ack['protocol'] == PROTOCOL
            await ws.send(json.dumps({'type': 'cancel', 'id': ack['id']}))
            final = await recv_json(ws)
            assert final['status'] == 'cancelled'
    finally:
        server.close()
        await server.wait_closed()
        tmp.cleanup()
    print('D2_WSS_CERT_FINGERPRINT_OK')


async def main():
    await case_version_rejected()
    await case_unauthenticated()
    await case_bad_token()
    await case_header_auth()
    await case_happy_path()
    await case_seq_out_of_order()
    await case_seq_duplicate()
    await case_second_active_rejected_then_cancel()
    await case_empty_end_no_input()
    await case_result_timeout_hard_limit()
    await case_cert_fingerprint_and_repair()


if __name__ == '__main__':
    asyncio.run(main())
    print('D2_ALL_OK')
