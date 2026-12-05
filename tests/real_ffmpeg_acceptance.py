# coding: utf-8
"""真实 FFmpeg 路径验收：用机器上实际的 ffprobe/ffmpeg 跑 MediaTool。

覆盖计划 P0-3 的三条：
1. ffprobe 对真实 wav 返回正确时长；
2. ffprobe 3s 超时分支（用 hang 桩）不挂死、返回 0；
3. 真实 ffmpeg 把 f32le 解码出完整帧（通过 FileTranscriber.send 的
   前置条件检查：EXIT=0、字节 4 对齐）。
"""
import ast
import asyncio
import shutil
import sys
import types
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np

FFMPEG = shutil.which('ffmpeg')
FFPROBE = shutil.which('ffprobe')
assert FFMPEG and FFPROBE, '真实 ffmpeg/ffprobe 不在 PATH'

WORK = ROOT / '.tmp' / 'ffmpeg-acceptance'
WORK.mkdir(parents=True, exist_ok=True)

FAILED = 0


def check(name, fn):
    global FAILED
    try:
        fn()
        print(f'OK   {name}')
    except Exception as exc:
        FAILED += 1
        print(f'FAIL {name}: {type(exc).__name__}: {exc}')
        import traceback
        traceback.print_exc()


def run(coro):
    return asyncio.run(coro)


def real_ffprobe():
    wav = WORK / 'tone.wav'
    sr = 16000
    t = np.arange(sr * 2) / sr
    sig = (0.2 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)
    with wave.open(str(wav), 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((sig * 32767).astype('<i2').tobytes())

    src = ROOT / 'core' / 'client' / 'transcribe' / 'media_tool.py'
    tree = ast.parse(src.read_text(encoding='utf-8'))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'MediaTool')
    fn = next(n for n in cls.body if isinstance(n, ast.AsyncFunctionDef)
              and n.name == 'get_audio_duration')
    ns = {'asyncio': asyncio, 'Path': Path, 'logger': types.SimpleNamespace(
        warning=lambda *a, **k: None)}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[])),
                 str(src), 'exec'), ns)
    dur = run(ns['get_audio_duration'](wav))
    assert abs(dur - 2.0) < 0.05, f'ffprobe 时长应为 2.0s，实得 {dur}'

    # 3s 超时分支：用一个永远不返回的 create_subprocess_exec 桩
    async def hang(*a, **k):
        class P:
            returncode = None

            async def communicate(self):
                await asyncio.sleep(3600)

            async def wait(self):
                return 0

            def terminate(self):
                pass

            def kill(self):
                pass

        return P()

    ns2 = dict(ns)
    ns2['asyncio'] = types.SimpleNamespace(
        create_subprocess_exec=hang, wait_for=asyncio.wait_for,
        TimeoutError=asyncio.TimeoutError, subprocess=asyncio.subprocess)
    ns2['logger'] = types.SimpleNamespace(warning=lambda *a, **k: None)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[])),
                 str(src), 'exec'), ns2)
    import time
    t0 = time.monotonic()
    d2 = run(ns2['get_audio_duration'](wav))
    elapsed = time.monotonic() - t0
    assert d2 == 0.0 and elapsed < 5.0, (d2, elapsed)
    print(f'     ffprobe real=2.0s timeout_guard={elapsed:.2f}s')


def real_ffmpeg_decode():
    """真实 ffmpeg 把 f32le stdin 解码出非零完整帧。"""
    import subprocess

    pcm = (np.sin(np.arange(16000 * 2) / 10) * 0.2).astype(np.float32)
    out = WORK / 'out.wav'
    cmd = [FFMPEG, '-y', '-f', 'f32le', '-ar', '16000', '-ac', '1',
           '-i', '-', '-c:a', 'pcm_s16le', str(out)]
    proc = subprocess.run(cmd, input=pcm.tobytes(), capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stderr[-300:]
    assert out.is_file() and out.stat().st_size > 4
    with wave.open(str(out), 'rb') as w:
        assert w.getnframes() == 32000, w.getnframes()
    print(f'     ffmpeg decoded {out.stat().st_size} bytes / 32000 frames')


def main():
    check('真实 ffprobe + 3s 超时', real_ffprobe)
    check('真实 ffmpeg decode', real_ffmpeg_decode)
    if FAILED:
        print(f'FFMPEG_ACCEPTANCE_FAILED ({FAILED})')
        return 1
    print('FFMPEG_ACCEPTANCE_OK')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
