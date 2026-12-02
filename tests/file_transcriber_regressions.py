# coding: utf-8
"""文件转录修复的运行时测试（未绑定变量修复 + P0-3 终包/输出保护契约）。"""
import asyncio
import importlib.util
import shutil
import sys
import tempfile
import types
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

client_pkg = types.ModuleType("core.client")
client_pkg.__path__ = [str(REPO / "core" / "client")]
client_pkg.logger = __import__("logging").getLogger("fake.client")
sys.modules["core.client"] = client_pkg

conn_pkg = types.ModuleType("core.client.connection")
conn_pkg.__path__ = [str(REPO / "core" / "client" / "connection")]
conn_pkg.WebSocketManager = object
sys.modules["core.client.connection"] = conn_pkg

trans_pkg = types.ModuleType("core.client.transcribe")
trans_pkg.__path__ = [str(REPO / "core" / "client" / "transcribe")]
trans_pkg.logger = __import__("logging").getLogger("fake.transcribe")
sys.modules["core.client.transcribe"] = trans_pkg


class MediaTool:
    @staticmethod
    async def get_audio_duration(file):
        return 0.0

    @staticmethod
    def build_ffmpeg_cmd(file):
        return ["ffmpeg"]


class ResultHandler:
    calls = []

    @staticmethod
    def save_results(file, message):
        ResultHandler.calls.append((file, message))
        return "saved"


media = types.ModuleType("core.client.transcribe.media_tool")
media.MediaTool = MediaTool
sys.modules["core.client.transcribe.media_tool"] = media

handler = types.ModuleType("core.client.transcribe.result_handler")
handler.ResultHandler = ResultHandler
sys.modules["core.client.transcribe.result_handler"] = handler

token_sync = types.ModuleType("core.tools.token_sync")
token_sync.sync_tokens_from_text = lambda *a, **k: None
sys.modules["core.tools.token_sync"] = token_sync

cfg = types.ModuleType("config_client")
cfg.ClientConfig = SimpleNamespace(
    file_seg_duration=15.0,
    file_seg_overlap=2.0,
    context="",
    language="auto",
    file_save_merge=True,
    file_save_txt=True,
    file_save_json=True,
    file_save_srt=True,
)
sys.modules["config_client"] = cfg

spec = importlib.util.spec_from_file_location(
    "core.client.transcribe.file_transcriber",
    REPO / "core" / "client" / "transcribe" / "file_transcriber.py")
mod = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = mod
spec.loader.exec_module(mod)


class FakeConsole:
    def __init__(self):
        self.lines = []

    def print(self, *a, **k):
        self.lines.append(" ".join(str(x) for x in a))


class FakeWS:
    def __init__(self, msgs=(), fail_after=None):
        self.msgs = list(msgs)
        self.sent = []
        self.fail_after = fail_after

    async def receive(self):
        return self.msgs.pop(0) if self.msgs else None

    async def send(self, message):
        if self.fail_after is not None and len(self.sent) >= self.fail_after:
            return False
        self.sent.append(message)
        return True


class FakeStdout:
    def __init__(self, data=b""):
        self.data = data

    async def read(self, n):
        out, self.data = self.data, b""
        return out


class ChunkedStdout:
    """模拟 read(N) 实际只返回 1/2/3/6 字节的短读。"""

    def __init__(self, chunks):
        self.chunks = list(chunks)

    async def read(self, n):
        return self.chunks.pop(0) if self.chunks else b""


class FakeProc:
    def __init__(self, stdout=None, rc=0):
        self.stdout = FakeStdout() if stdout is None else stdout
        self.stderr = None
        self.returncode = None
        self.rc = rc
        self.terminated = False
        self.killed = False

    async def wait(self):
        self.returncode = self.rc
        return self.rc

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


def msg(final=False, status='ok', text='ok', error='', task_id='task-1', duration=1.0):
    return SimpleNamespace(
        task_id=task_id, error=error, status=status, is_final=final, duration=duration,
        time_complete=10.0, time_start=5.0, text=text,
    )


def make(msgs=(), fail_after=None):
    t = mod.FileTranscriber.__new__(mod.FileTranscriber)
    t.app = SimpleNamespace(ws=FakeWS(msgs, fail_after=fail_after))
    t.file = Path("demo.mp3")
    t.task_id = 'task-1'
    t._apply_hotwords = lambda m: None
    return t


async def run_send(t, proc):
    original_create = mod.asyncio.create_subprocess_exec

    async def fake_create(*a, **k):
        return proc

    mod.asyncio.create_subprocess_exec = fake_create
    try:
        return await t.send()
    finally:
        mod.asyncio.create_subprocess_exec = original_create


async def run_send_create_fail(t):
    original_create = mod.asyncio.create_subprocess_exec

    async def fail_create(*a, **k):
        raise OSError("no ffmpeg")

    mod.asyncio.create_subprocess_exec = fail_create
    try:
        return await t.send()
    finally:
        mod.asyncio.create_subprocess_exec = original_create


async def main():
    fake = FakeConsole()
    mod.console = fake

    # 1) 连接断开：receive() 返回 None，不能抛 NameError，也不能保存
    ResultHandler.calls.clear()
    t = make([None])
    r = await t.receive()
    assert r == 'error', r
    assert ResultHandler.calls == [], ResultHandler.calls

    # 2) 正常终帧仍然保存一次
    ResultHandler.calls.clear()
    t = make([msg(final=True)])
    r = await t.receive()
    assert r == 'ok' and len(ResultHandler.calls) == 1, (r, ResultHandler.calls)

    # 2b) 短最终包（如单字）仍然保存
    ResultHandler.calls.clear()
    t = make([msg(final=True, text='嗯')])
    r = await t.receive()
    assert r == 'ok' and len(ResultHandler.calls) == 1, (r, ResultHandler.calls)

    # 2c) 错误后晚到终包：锁定失败，不保存
    ResultHandler.calls.clear()
    t = make([msg(final=False, error='引擎中断', status='failed'), msg(final=True)])
    r = await t.receive()
    assert r == 'failed' and ResultHandler.calls == [], (r, ResultHandler.calls)

    # 2d) 终帧本身是错误：不保存
    ResultHandler.calls.clear()
    t = make([msg(final=True, error='引擎失败', status='failed')])
    r = await t.receive()
    assert r == 'failed' and ResultHandler.calls == [], (r, ResultHandler.calls)

    # 2e) 错误 id 的终帧被忽略，不保存
    ResultHandler.calls.clear()
    t = make([msg(final=True, task_id='other-task'), None])
    r = await t.receive()
    assert r == 'error' and ResultHandler.calls == [], (r, ResultHandler.calls)

    # 2f) 只有进度没有终包：不保存
    ResultHandler.calls.clear()
    t = make([msg(final=False), msg(final=False), None])
    r = await t.receive()
    assert r == 'error' and ResultHandler.calls == [], (r, ResultHandler.calls)

    # 2g) 空音轨（no_input）终帧：不保存
    ResultHandler.calls.clear()
    t = make([msg(final=True, status='no_input', text='', error='没有有效音频输入')])
    r = await t.receive()
    assert r == 'no_input' and ResultHandler.calls == [], (r, ResultHandler.calls)

    # 2h) 取消终帧：不保存
    ResultHandler.calls.clear()
    t = make([msg(final=True, status='cancelled', text='')])
    r = await t.receive()
    assert r == 'cancelled' and ResultHandler.calls == [], (r, ResultHandler.calls)

    # 2i) 空文本的 ok 终帧（旧服务端空成功）：按无可交付文本，不保存
    ResultHandler.calls.clear()
    t = make([msg(final=True, status='ok', text='')])
    r = await t.receive()
    assert r == 'no_text' and ResultHandler.calls == [], (r, ResultHandler.calls)

    # 3) 空音轨：send 不发终包（新契约，替代旧"空输出仍发终帧"断言）
    t = make()
    proc = FakeProc()
    ok = await run_send(t, proc)
    assert ok is False and len(t.app.ws.sent) == 0, (ok, t.app.ws.sent)
    assert t._audio_duration == 0.0

    # 3b) 1/2/3/6 字节短读：数据完整转发，rc=0 后发终包
    t = make()
    payload = b"\x00" + b"\x01\x02" + b"\x03\x04\x05" + b"\x06\x07\x08\x09\x0a\x0b"
    proc = FakeProc(stdout=ChunkedStdout([b"\x00", b"\x01\x02", b"\x03\x04\x05",
                                          b"\x06\x07\x08\x09\x0a\x0b"]))
    ok = await run_send(t, proc)
    assert ok is True
    data_msgs = [m for m in t.app.ws.sent if not m.is_final]
    assert len(data_msgs) == 4 and t.app.ws.sent[-1].is_final
    import base64
    joined = b"".join(base64.b64decode(m.data) for m in data_msgs)
    assert joined == payload, (joined, payload)

    # 3c) ffmpeg rc=1 且 0 字节：不发终包
    t = make()
    proc = FakeProc(rc=1)
    ok = await run_send(t, proc)
    assert ok is False and t.app.ws.sent == []

    # 3d) ffmpeg rc=1 且先吐了 PCM：数据已发，但不发终包
    t = make()
    proc = FakeProc(stdout=FakeStdout(b"\x00\x01\x02\x03"), rc=1)
    ok = await run_send(t, proc)
    assert ok is False
    assert len(t.app.ws.sent) == 1 and not t.app.ws.sent[0].is_final

    # 3e) 尾残字节（非 4 字节对齐）：已收到的数据非终包可发，但不发终包
    t = make()
    proc = FakeProc(stdout=FakeStdout(b"\x00\x01\x02"))
    ok = await run_send(t, proc)
    assert ok is False
    assert len(t.app.ws.sent) == 1 and not t.app.ws.sent[0].is_final

    # 3f) 上传中途发送失败：终止进程、不发终包
    t = make(fail_after=1)
    proc = FakeProc(stdout=FakeStdout(b"\x00\x01\x02\x03\x04\x05\x06\x07"))
    ok = await run_send(t, proc)
    assert ok is False and proc.terminated
    assert all(not m.is_final for m in t.app.ws.sent)

    # 4) 子进程创建失败：返回 False，不能崩
    t = make()
    ok = await run_send_create_fail(t)
    assert ok is False

    # 5) stdout 为 None：显式判断后走 ConnectionError 分支并 terminate
    t = make()
    proc = FakeProc()
    proc.stdout = None
    ok = await run_send(t, proc)
    assert ok is False and proc.terminated, "stdout 为 None 时应终止子进程"

    print("FILETRANS_SEND_CONTRACT_OK")

    # ===== 真实 ResultHandler：唯一结果目录 + 哨兵保护 + 失败清理 =====
    # core.tools.srt_from_txt 依赖 typer（本测试环境不装额外包），用桩替之；
    # 结果目录/哨兵/失败清理逻辑仍由真实的 result_handler.py 执行
    tools_pkg = types.ModuleType("core.tools")
    tools_pkg.__path__ = [str(REPO / "core" / "tools")]
    srt_stub = types.ModuleType("core.tools.srt_from_txt")

    def _fake_generate(words, text_lines, srt_file):
        Path(srt_file).write_text("1\n00:00:00,000 --> 00:00:01,000\n甲\n", encoding="utf-8")

    srt_stub.generate_srt_file = _fake_generate
    tools_pkg.srt_from_txt = srt_stub
    sys.modules["core.tools"] = tools_pkg
    sys.modules["core.tools.srt_from_txt"] = srt_stub

    rh_spec = importlib.util.spec_from_file_location(
        "core.client.transcribe.result_handler",
        REPO / "core" / "client" / "transcribe" / "result_handler.py")
    rh = importlib.util.module_from_spec(rh_spec)
    sys.modules[rh_spec.name] = rh
    rh_spec.loader.exec_module(rh)

    def make_message(text="甲。乙。", tokens=None, timestamps=None):
        return SimpleNamespace(
            text=text,
            text_accu=text,
            tokens=tokens if tokens is not None else ['甲', '乙'],
            timestamps=timestamps if timestamps is not None else [0.0, 0.5],
        )

    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        media_file = work / "demo.mp3"
        media_file.write_bytes(b"MEDIA")
        txt_sentinel = work / "demo.txt"
        srt_sentinel = work / "demo.srt"
        txt_sentinel.write_bytes(b"OLD TXT SENTINEL")
        srt_sentinel.write_bytes(b"OLD SRT SENTINEL")

        def result_dirs():
            return sorted(p for p in work.glob("demo.result.*") if p.is_dir())

        # A) 成功：只发布新目录一次，工件齐全，哨兵逐字节不变
        rh.ResultHandler.save_results(media_file, make_message())
        dirs = result_dirs()
        assert len(dirs) == 1, dirs
        out = dirs[0]
        assert (out / "merge.txt").read_text(encoding="utf-8") == "甲。乙。"
        assert (out / "transcript.txt").exists()
        assert (out / "result.json").exists()
        assert (out / "subtitle.srt").exists()
        assert not list(work.glob("*.tmp")), "临时目录不得残留"
        assert txt_sentinel.read_bytes() == b"OLD TXT SENTINEL"
        assert srt_sentinel.read_bytes() == b"OLD SRT SENTINEL"

        # B) file_save_txt=false：不产生 transcript.txt，且绝不删除已有 demo.txt
        cfg.ClientConfig.file_save_txt = False
        try:
            before = len(result_dirs())
            rh.ResultHandler.save_results(media_file, make_message("丙。"))
            dirs = result_dirs()
            assert len(dirs) == before + 1, dirs
            newest = max(dirs, key=lambda p: p.stat().st_mtime_ns)
            assert not (newest / "transcript.txt").exists()
            assert txt_sentinel.read_bytes() == b"OLD TXT SENTINEL", "旧 txt 不得被删除"
            assert srt_sentinel.read_bytes() == b"OLD SRT SENTINEL"
        finally:
            cfg.ClientConfig.file_save_txt = True

        # C) 写第 2 个工件失败（srt 生成抛错）：不发布目录、清理 staging、哨兵不变
        original_gen = rh.srt_from_txt.generate_srt_file
        def boom(*a, **k):
            raise OSError("disk full")
        rh.srt_from_txt.generate_srt_file = boom
        try:
            before = len(result_dirs())
            rh.ResultHandler.save_results(media_file, make_message("丁。"))
            assert len(result_dirs()) == before, "失败不得发布结果目录"
            assert not list(work.glob("*.tmp")), "失败后不得残留 staging"
            assert txt_sentinel.read_bytes() == b"OLD TXT SENTINEL"
            assert srt_sentinel.read_bytes() == b"OLD SRT SENTINEL"
        finally:
            rh.srt_from_txt.generate_srt_file = original_gen

        # D) 同名目录冲突：绝不覆盖，换唯一目录名
        first = result_dirs()
        # 强制制造一次重名：直接创建 next uuid 目录会不可控，这里验证 with_suffix 结果唯一
        rh.ResultHandler.save_results(media_file, make_message("戊。"))
        second = result_dirs()
        assert len(second) == len(first) + 1
        assert len(set(second)) == len(second)

    print("FILETRANS_RESULT_DIR_CONTRACT_OK")
    print("FILETRANS_UNBOUND_OK")


asyncio.run(main())
