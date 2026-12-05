# coding: utf-8
"""剩余批次（P0-2 / P0-4 / P1-1 / P1-2 / P1-3 / P1-4 / P2）定向回归。

与其余回归一样，用 AST 从真实源码提取被测方法，避免 import 整个客户端
（Windows 专有依赖在 CI 的 ubuntu 上装不齐）。
"""
import ast
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

FAILED = 0


def check(name, fn):
    global FAILED
    try:
        fn()
        print(f'OK   {name}')
    except Exception as exc:  # noqa: BLE001
        FAILED += 1
        print(f'FAIL {name}: {type(exc).__name__}: {exc}')
        import traceback
        traceback.print_exc()


def extract_class_methods(path, class_name, names, namespace):
    tree = ast.parse(Path(path).read_text(encoding='utf-8'))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name)
    wanted = [n for n in cls.body
              if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    assert {n.name for n in wanted} == set(names), f'缺方法: {names}'
    exec(compile(ast.fix_missing_locations(ast.Module(body=wanted, type_ignores=[])),
                 str(path), 'exec'), namespace)
    return {n: namespace[n] for n in names}


class _Logger:
    def __getattr__(self, name):
        return lambda *a, **k: None


# ---------------------------------------------------------------- P1-2

def p1_2_device_index() -> None:
    """_pick_input_device 必须返回枚举到的真实索引，start 必须把它传下去。

    这是计划 P1-2 的硬要求：device=None 会让 PortAudio 再解析一次系统默认，
    默认端点刚失效时就会选到别的输入设备（或选不到），表现为"流已启动但没声音"。
    """
    # 构造最小命名空间：只用真实方法体，依赖用桩
    src = ROOT / 'core' / 'client' / 'audio' / 'stream.py'

    class FakeDefault:
        device = (2, -1)   # 默认输入索引=2

    devices = [
        {'name': 'mic-a', 'index': 0, 'max_input_channels': 1, 'hostapi': 0},
        {'name': 'mic-b', 'index': 2, 'max_input_channels': 2, 'hostapi': 0},
    ]

    class FakeSD:
        class PortAudioError(Exception):
            pass

        default = FakeDefault()

        @staticmethod
        def query_devices(kind=None):
            if kind == 'input':
                return devices[1]
            return devices

        @staticmethod
        def query_hostapis():
            return [{'name': 'Windows WASAPI'}]

    class FakeStream:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            FakeStream.last = self

        def start(self):
            pass

    captured = {}

    def fake_input_stream(**kwargs):
        captured.update(kwargs)
        return FakeStream(**kwargs)

    FakeSD.InputStream = fake_input_stream

    from typing import Optional, Tuple
    ns = {
        'Tuple': Tuple,
        'Optional': Optional,
        'sd': FakeSD,
        'logger': _Logger(),
        'console': types.SimpleNamespace(print=lambda *a, **k: None),
        'time': __import__('time'),
        'threading': __import__('threading'),
        'np': __import__('numpy'),
        'sys': sys,
    }
    methods = extract_class_methods(
        src, 'AudioStreamManager', ['_pick_input_device', '_safe_name'], ns)

    class Obj:
        _pick_input_device = methods['_pick_input_device']
        _safe_name = methods['_safe_name']

    obj = Obj()
    picked = obj._pick_input_device()
    assert len(picked) == 4, f'应返回 4 元组，实得 {picked!r}'
    index, device, name, channels = picked
    assert index == 2, f'默认输入索引应为 2，实得 {index!r}'
    assert name == 'mic-b' and channels == 2, picked

    # 断言 start() 的调用点真的用了 device_index（AST 层面检查实参）
    tree = ast.parse(src.read_text(encoding='utf-8'))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'AudioStreamManager')
    start_fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == 'start')
    calls = [n for n in ast.walk(start_fn)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and n.func.attr == 'InputStream']
    assert calls, 'start() 里找不到 sd.InputStream 调用'
    device_kw = None
    for kw in calls[0].keywords:
        if kw.arg == 'device':
            device_kw = ast.unparse(kw.value)
    assert device_kw == 'device_index', f'sd.InputStream 的 device 实参应为 device_index，实得 {device_kw!r}'


# ---------------------------------------------------------------- P0-4

def p0_4_window_signature_installed() -> None:
    """录音开始时必须捕获前台窗口签名，并登记到 pending。"""
    task_src = (ROOT / 'core' / 'client' / 'shortcut' / 'task.py').read_text(encoding='utf-8')
    tree = ast.parse(task_src)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'ShortcutTask')
    launch = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == 'launch')
    body = ast.unparse(launch)
    assert 'window_signature(get_active_window_info())' in body,         'launch() 未在录音开始时捕获窗口签名'
    assert 'register_pending' in body and 'target_window' in body,         'launch() 未把窗口签名传给 register_pending'

    rp_src = (ROOT / 'core' / 'client' / 'output' / 'result_processor.py').read_text(encoding='utf-8')
    rp = ast.parse(rp_src)
    proc = next(n for n in rp.body if isinstance(n, ast.ClassDef) and n.name == 'ResultProcessor')
    handle = next(n for n in proc.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == '_handle_message')
    hbody = ast.unparse(handle)
    assert 'target_signature' in hbody and 'current_signature' in hbody,         '_handle_message 未复核窗口签名'
    # 复核必须发生在 output/LLM 之前
    idx_check = hbody.index('current_signature != target_signature')
    idx_output = hbody.index('self.output.output') if 'self.output.output' in hbody else len(hbody)
    assert idx_check < idx_output, '窗口复核必须在输出之前'

    enter = next(n for n in rp.body if isinstance(n, ast.AsyncFunctionDef) and n.name == '_auto_enter')
    ebody = ast.unparse(enter)
    assert 'window_signature' in ebody, '_auto_enter 未复核窗口'
    assert 'return' in ebody, '_auto_enter 未在窗口变化时取消'


def p0_4_clipboard_not_clobbered() -> None:
    """粘贴输出时，用户新复制的剪贴板内容不能被覆盖式还原弄丢。"""
    import asyncio as _asyncio

    src = ROOT / 'core' / 'client' / 'output' / 'text_output.py'
    state = {'clip': 'user-old'}

    class FakePyclip:
        @staticmethod
        def paste():
            return state['clip'].encode('utf-8')

        @staticmethod
        def copy(value):
            state['clip'] = value if isinstance(value, str) else str(value)

    class FakeController:
        def pressed(self, *a, **k):
            return _NullCtx()

        def tap(self, *a, **k):
            pass

    class _NullCtx:
        def __enter__(self):
            return None

        def __exit__(self, *a):
            return False

    ns = {
        'asyncio': _asyncio,
        'pyclip': FakePyclip,
        'pynput_keyboard': types.SimpleNamespace(Controller=FakeController, Key=types.SimpleNamespace(ctrl='ctrl', cmd='cmd')),
        'platform': types.SimpleNamespace(system=lambda: 'Windows'),
        'Config': types.SimpleNamespace(restore_clip=True),
        'logger': _Logger(),
        'TextOutput': object,
    }
    methods = extract_class_methods(src, 'TextOutput', ['_paste_text'], ns)

    class Obj:
        _paste_text = methods['_paste_text']

    obj = Obj()

    # 场景 1：用户没动剪贴板 → 应还原为旧内容
    state['clip'] = 'user-old'
    _asyncio.run(obj._paste_text('识别结果'))
    assert state['clip'] == 'user-old', f'应还原旧剪贴板，实得 {state["clip"]!r}'

    # 场景 2：用户在这 0.1s 内复制了新内容 → 不能覆盖
    state['clip'] = 'user-old'
    orig_copy = FakePyclip.copy

    def copy_then_user(replace):
        orig_copy(replace)
        # 模拟用户立刻复制了别的东西
        state['clip'] = 'user-new'

    FakePyclip.copy = staticmethod(copy_then_user)
    _asyncio.run(obj._paste_text('识别结果'))
    assert state['clip'] == 'user-new', f'不得覆盖用户新剪贴板，实得 {state["clip"]!r}'
    FakePyclip.copy = staticmethod(orig_copy)


def p0_4_pending_keeps_window() -> None:
    """recorder 的二次 register_pending 不得把 launch 捕获的窗口清空。"""
    src = ROOT / 'core' / 'client' / 'state.py'
    methods = extract_class_methods(src, 'ClientState', ['register_pending'], {'Dict': dict, 'Optional': object})

    class FakeState:
        def __init__(self):
            self.pending_tasks = {}
            self.attempt_outcomes = {}
            self.connection_generation = 1
            self.final_tombstones = set()

        register_pending = methods['register_pending']

    st = FakeState()
    assert st.register_pending('t1', 5, '123|notepad.exe') is True
    assert st.pending_tasks['t1'][1] == '123|notepad.exe'
    # 二次登记不传窗口
    assert st.register_pending('t1', 5) is True
    assert st.pending_tasks['t1'][1] == '123|notepad.exe', '二次登记把窗口签名清空了'


# ---------------------------------------------------------------- P1-1

def p1_1_session_isolation() -> None:
    """两个连接用同一个 task_id 必须各自独立，不混会话。"""
    src = ROOT / 'core' / 'server' / 'state.py'
    tree = ast.parse(src.read_text(encoding='utf-8'))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'WorkerState')
    wanted = [n for n in cls.body
              if isinstance(n, ast.FunctionDef) and n.name in ('get_session', 'cleanup_sessions')]
    class _RecognitionSession:
        def __init__(self, task_id=None, result=None):
            self.task_id, self.result = task_id, result

    class _Result:
        def __init__(self, task_id='', socket_id='', type=''):
            self.task_id, self.socket_id, self.type = task_id, socket_id, type

    ns = {'Dict': dict, 'ListProxy': object,
          'RecognitionSession': _RecognitionSession, 'Result': _Result}
    exec(compile(ast.fix_missing_locations(ast.Module(body=wanted, type_ignores=[])),
                 str(src), 'exec'), ns)

    class FakeSession:
        def __init__(self, task_id, result):
            self.task_id = task_id
            self.result = result

    class FakeResult:
        def __init__(self, task_id, socket_id, type):
            self.task_id, self.socket_id, self.type = task_id, socket_id, type

    class FakeState:
        def __init__(self):
            self.sessions = {}

        get_session = ns['get_session']
        cleanup_sessions = ns['cleanup_sessions']

    st = FakeState()
    a = st.get_session('same-id', 'sock-a', 'mic')
    b = st.get_session('same-id', 'sock-b', 'mic')
    assert a is not b, '同 task_id 不同 socket 必须得到不同会话'
    assert a.result.socket_id == 'sock-a' and b.result.socket_id == 'sock-b'
    assert len(st.sessions) == 2, st.sessions.keys()

    # 同 socket 同 id 复用同一会话
    assert st.get_session('same-id', 'sock-a', 'mic') is a


def p1_1_task_buffer_isolation() -> None:
    """TaskBuffer 必须按 (socket_id, task_id) 分桶。"""
    from collections import OrderedDict, deque
    src = ROOT / 'core' / 'server' / 'worker' / 'task_handler.py'
    tree = ast.parse(src.read_text(encoding='utf-8'))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'TaskBuffer')
    ns = {'OrderedDict': OrderedDict, 'deque': deque, 'logger': _Logger(),
          'WorkerState': object}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[cls], type_ignores=[])),
                 str(src), 'exec'), ns)
    TaskBuffer = ns['TaskBuffer']

    class FakeWorkerState:
        def __init__(self):
            self.sessions = {}

        def get_session(self, tid, sid='', source=''):
            self.sessions[(sid, tid)] = object()

    buf = TaskBuffer(FakeWorkerState())
    t1 = types.SimpleNamespace(task_id='dup', socket_id='s1', type='mic')
    t2 = types.SimpleNamespace(task_id='dup', socket_id='s2', type='mic')
    buf.enqueue(t1)
    buf.enqueue(t2)
    assert len(buf._buffers) == 2, f'应有两个独立桶，实得 {list(buf._buffers)}'
    got = {buf.pop().socket_id, buf.pop().socket_id}
    assert got == {'s1', 's2'}, got


def p1_1_v1_validation() -> None:
    """非法 v1 帧必须被拒绝，不进识别队列。"""
    import base64
    import struct

    src = ROOT / 'core' / 'server' / 'connection' / 'ws_recv.py'
    tree = ast.parse(src.read_text(encoding='utf-8'))
    wanted = []
    for n in tree.body:
        if isinstance(n, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id.startswith(('MAX_', 'MIN_'))
                for t in n.targets):
            wanted.append(n)
        elif isinstance(n, ast.ClassDef) and n.name == 'AudioMessageError':
            wanted.append(n)
        elif isinstance(n, ast.FunctionDef) and n.name in ('_is_finite_float32', 'validate_v1_message'):
            wanted.append(n)
    ns = {'b64decode': lambda data, validate=False: base64.b64decode(data, validate=validate),
          'AudioMessage': object}
    exec(compile(ast.fix_missing_locations(ast.Module(body=wanted, type_ignores=[])),
                 str(src), 'exec'), ns)
    validate = ns['validate_v1_message']
    Error = ns['AudioMessageError']

    def msg(**kw):
        base = dict(source='mic', seg_duration=2.0, seg_overlap=0.0,
                    data=base64.b64encode(struct.pack('<4f', 0.1, 0.2, 0.3, 0.4)).decode())
        base.update(kw)
        return types.SimpleNamespace(**base)

    validate(msg())  # 正常帧不抛

    bad = [
        dict(source='cloud'),
        dict(seg_duration=0.5),                      # 低于 1s
        dict(seg_duration=90.0),                     # 高于 60s
        dict(seg_overlap=2.0),                       # overlap >= seg
        dict(seg_overlap=6.0),                       # overlap > 5s
        dict(data='!!!'),                            # 非 base64
        dict(data=base64.b64encode(b'abc').decode()),  # 非 4 字节倍数
        dict(data=base64.b64encode(struct.pack('<f', float('nan'))).decode()),
        dict(data=base64.b64encode(b'x' * (6 * 1024 * 1024 + 4)).decode()),
    ]
    for case in bad:
        try:
            validate(msg(**case))
        except Error:
            continue
        raise AssertionError(f'非法帧未被拒绝: {list(case)}')


# ---------------------------------------------------------------- P0-2

def p0_2_pcm_part_and_recovery() -> None:
    """录音期间必须持续落盘 .pcm.part + 元数据；崩溃后可恢复出正确 WAV。"""
    import json
    import os
    import tempfile
    import wave

    # 隔离加载 file_manager：直接 import core.client 会拉起整个客户端
    # （markdown/tkhtmlview 等 Windows 依赖在 CI 上装不齐）
    import importlib.util

    pkg = types.ModuleType('_p02_probe')
    pkg.__path__ = [str(ROOT / 'core' / 'client' / 'audio')]
    pkg.logger = _Logger()
    sys.modules['_p02_probe'] = pkg
    if 'config_client' not in sys.modules:
        sys.modules['config_client'] = types.SimpleNamespace(
            ClientConfig=types.SimpleNamespace(audio_name_len=60))
    spec = importlib.util.spec_from_file_location(
        '_p02_probe.file_manager',
        str(ROOT / 'core' / 'client' / 'audio' / 'file_manager.py'))
    fm_mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = fm_mod
    spec.loader.exec_module(fm_mod)
    AudioFileManager = fm_mod.AudioFileManager
    import numpy as np

    old_cwd = os.getcwd()
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(tmp)
        try:
            fm = AudioFileManager()
            # 固定用 WAV 分支，避免测试机是否装 ffmpeg 影响结果
            fm._has_ffmpeg = False
            fm.create(1, time_start=1700000000.0)
            part = fm._pcm_path
            meta = fm._meta_path
            assert part is not None and part.is_file(), '未创建 .pcm.part'
            assert meta is not None and meta.is_file(), '未创建元数据'
            assert part.name.endswith('.pcm.part') and uuid_like(part.name)

            # 写两段：第一段 960 样本（20ms@48k），检查点后写第二段
            fm.write(np.zeros(960, dtype=np.float32))
            fm._last_checkpoint = 0.0  # 强制下次写触发检查点
            fm.write(np.ones(960, dtype=np.float32) * 0.5)
            data = json.loads(meta.read_text(encoding='utf-8'))
            assert data['bytes'] == 960 * 2 * 2, data
            assert data['status'] == 'recording'

            # 模拟崩溃：不调用 finish，直接丢弃对象
            fm._pcm_handle.flush()
            fm._pcm_handle.close()
            fm._pcm_handle = None
            # 测试收尾：正常 wave 句柄也要关，否则 Windows 上目录删不掉
            try:
                fm.file_handle.close()
            except Exception:
                pass
            fm.file_handle = None

            report = AudioFileManager.recover_pending(Path(tmp))
            assert len(report['recovered']) == 1, report
            out = Path(report['recovered'][0])
            with wave.open(str(out), 'rb') as w:
                assert w.getnframes() == 1920, w.getnframes()
                assert w.getframerate() == 48000 and w.getnchannels() == 1

            # 孤立文件（无元数据）只报告，不猜格式
            orphan = Path(tmp) / 'x.pcm.part'
            orphan.write_bytes(bytes(8))
            rep2 = AudioFileManager.recover_pending(Path(tmp))
            assert str(orphan) in rep2['orphans'], rep2

            # 尾块非整帧时按帧向下取整
            part2 = Path(tmp) / 'y.pcm.part'
            part2.write_bytes(bytes(7))   # 7 字节，1 帧=2 字节 -> 6
            (Path(tmp) / 'y.pcm.part.json').write_text(json.dumps(
                {'sample_rate': 48000, 'channels': 1, 'bytes': 7}), encoding='utf-8')
            rep3 = AudioFileManager.recover_pending(Path(tmp))
            assert any(p.endswith('.wav') for p in rep3['recovered']), rep3
        finally:
            os.chdir(old_cwd)


def uuid_like(name: str) -> bool:
    """文件名里应含 12 位十六进制 uuid 片段。"""
    import re
    return bool(re.search(r'[0-9a-f]{12}', name))


# ---------------------------------------------------------------- P1-3

def p1_3_job_object_ownership() -> None:
    """Windows：Job Object 关闭句柄必须回收子进程树（不靠 pid 猜测）。"""
    import os
    import time
    if os.name != 'nt':
        print('     SKIP P1-3（非 Windows）')
        return
    import subprocess
    from core.tools.proc_owner import ProcessOwner

    proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
    try:
        owner = ProcessOwner(proc.pid)
        assert owner.attach(proc), 'AssignProcessToJobObject 失败'
        assert proc.poll() is None
        owner.close()
        for _ in range(60):
            if proc.poll() is not None:
                break
            time.sleep(0.1)
        assert proc.poll() is not None, '关闭 job 句柄后子进程仍存活'
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


# ---------------------------------------------------------------- P1-4

def p1_4_runtime_report() -> None:
    """能力报告要区分 requested/effective，并如实标注时间戳质量。"""
    src = ROOT / 'core' / 'server' / 'worker' / 'model_loader.py'
    tree = ast.parse(src.read_text(encoding='utf-8'))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'ModelLoader')
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef)
              and n.name == '_build_runtime_report')

    class Caps:
        TIMESTAMPS = 'TIMESTAMPS'
        PUNC = 'PUNC'
        HOTWORDS = 'HOTWORDS'

    class FakeConfig:
        model_type = 'firedasr_onnx'
        language = 'auto'
        firedasr_onnx = types.SimpleNamespace(onnx_provider='cuda')

    class FakeEngine:
        name = 'FireRedASR2'
        effective_device = 'cuda'
        language = 'auto'

    ns = {'Config': FakeConfig, 'EngineCapabilities': Caps, 'logger': _Logger()}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[])),
                 str(src), 'exec'), ns)

    class Obj:
        _build_runtime_report = ns['_build_runtime_report']

    obj = Obj()
    obj.recognizer = FakeEngine()
    obj.punc_model = None
    obj.aligner = None
    report = obj._build_runtime_report([Caps.TIMESTAMPS])
    assert report['requested_engine'] == 'firedasr_onnx'
    assert report['effective_engine'] == 'FireRedASR2'
    assert report['requested_device'] == 'cuda'
    assert report['effective_device'] == 'cuda'
    assert report['timestamp_quality'] == 'estimated', report

    obj.aligner = object()   # 挂了对齐器 → aligned
    report = obj._build_runtime_report([Caps.TIMESTAMPS])
    assert report['timestamp_quality'] == 'aligned', report

    obj.aligner = None       # 无对齐器且引擎无时间戳 → none
    report = obj._build_runtime_report([])
    assert report['timestamp_quality'] == 'none', report


# ---------------------------------------------------------------- P2

def p2_packaging_contract() -> None:
    """发布打包必须：无 junction、带 SHA256 清单、CI 解压校验。"""
    spec = (ROOT / 'build.spec').read_text(encoding='utf-8')
    assert 'mklink' not in spec, 'build.spec 仍在用 mklink junction'
    assert 'copytree' in spec, 'build.spec 未复制运行时目录'
    for name in ('THIRD-PARTY-NOTICES.md', 'config_local.example.yaml'):
        assert name in spec, f'my_files 缺少 {name}'

    zr = (ROOT / 'zip_release.py').read_text(encoding='utf-8')
    assert 'write_release_manifest' in zr, 'zip_release 未生成发布清单'
    assert 'sha256' in zr.lower(), 'zip_release 未计算 SHA256'
    assert 'REQUIRED_NOTICES' in zr, 'zip_release 未校验声明文件'

    wf = (ROOT / '.github' / 'workflows' / 'windows-package.yml').read_text(encoding='utf-8')
    assert '解压到干净目录' in wf or '解压' in wf, 'workflow 缺少解压 smoke'
    assert 'sha256' in wf.lower() or 'Get-FileHash' in wf, 'workflow 未校验 SHA256'
    assert 'manifest.json' in wf, 'workflow 未校验 manifest'


def main() -> int:
    check('P1-2 设备索引传递', p1_2_device_index)
    check('P2 打包契约', p2_packaging_contract)
    check('P1-4 运行时能力报告', p1_4_runtime_report)
    check('P1-3 Job Object 回收子进程树', p1_3_job_object_ownership)
    check('P0-2 PCM 检查点与恢复', p0_2_pcm_part_and_recovery)
    check('P1-1 会话按 socket+task 隔离', p1_1_session_isolation)
    check('P1-1 TaskBuffer 按 socket+task 分桶', p1_1_task_buffer_isolation)
    check('P1-1 v1 输入校验', p1_1_v1_validation)
    check('P0-4 pending 保留窗口签名', p0_4_pending_keeps_window)
    check('P0-4 窗口签名捕获与送字前复核', p0_4_window_signature_installed)
    check('P0-4 剪贴板不被覆盖', p0_4_clipboard_not_clobbered)
    print()
    if FAILED:
        print(f'HARDENING_FAILED ({FAILED})')
        return 1
    print('ALL_HARDENING_TESTS_OK')
    return 0


if __name__ == '__main__':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except (AttributeError, ValueError):
        pass
    raise SystemExit(main())
