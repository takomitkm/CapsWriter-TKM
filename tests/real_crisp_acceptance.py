# coding: utf-8
"""C2 真实 CrispASR 二进制验收：本机已起 crispasr.exe --server @18099。

验证两件事：
1. 客户端优先走 POST /v1/audio/transcriptions（新端点），拿到合法 text；
2. GET /health 的 status=ok + backend 非空才放行（C2 健康门禁）。

不再起子进程：server_client.start() 会自己拉 crispasr.exe，
这里用 _post_wav 直接对已运行的真实服务发请求。
"""
import importlib.util
import socket
import sys
import types
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
logger = types.ModuleType('_log')
logger.logger = types.SimpleNamespace(
    info=lambda *a, **k: None, warning=lambda *a, **k: None,
    error=lambda *a, **k: None, debug=lambda *a, **k: None)

# 复刻真实包层级，让 `from .. import logger` 可解析
for name in ('_crisp', '_crisp.core', '_crisp.core.server',
             '_crisp.core.server.engines', '_crisp.core.server.engines.crispasr_qwen3'):
    mod_pkg = types.ModuleType(name)
    mod_pkg.__path__ = []
    sys.modules[name] = mod_pkg
sys.modules['_crisp.core.server.engines'].logger = logger.logger
sys.modules['_crisp.core.server.engines.crispasr_qwen3'].logger = logger.logger
spec = importlib.util.spec_from_file_location(
    '_crisp.core.server.engines.crispasr_qwen3.server_client',
    str(ROOT / 'core' / 'server' / 'engines' / 'crispasr_qwen3' / 'server_client.py'))
mod = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = mod
spec.loader.exec_module(mod)

wav_path = Path('S:/apps/llm/agentwork/.tmp/p02/probe3s.wav')
wav = wav_path.read_bytes()

cfg = types.SimpleNamespace(
    port=18099, start_timeout=5, warmup=False, model_path='real',
    api_key='', crispasr_exe_path='x', host='127.0.0.1')

client = mod.CrispAsrServerClient.__new__(mod.CrispAsrServerClient)
client.cfg = cfg
client._port = 18099
client._endpoint = None

# 1) 健康门禁
info = client._health(timeout=3.0)
assert info.get('status') == 'ok' and info.get('backend'), info
assert client._health_ok(info)
print(f'REAL_HEALTH_OK backend={info["backend"]}')

# 2) 新端点真实识别
data = client._post_wav(wav, timeout=60.0)
assert client._endpoint == '/v1/audio/transcriptions', client._endpoint
text = data.get('text')
assert isinstance(text, str), f'text missing: {data}'
print(f'REAL_TRANSCRIPTIONS_OK text={text!r} endpoint={client._endpoint}')

# 3) 显式指到旧端点也应可读（对照夹具已有，这里只确认真实二进制兼容）
client._endpoint = '/inference'
data2 = client._post_wav(wav, timeout=60.0)
assert isinstance(data2.get('text'), str), data2
print(f'REAL_LEGACY_INFERENCE_OK text={data2["text"]!r}')

print('REAL_CRISP_ACCEPTANCE_OK')
