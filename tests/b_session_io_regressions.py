# coding: utf-8
"""B 批定向回归：录音块完整、公平调度、终态幂等。

用 AST 从实际源码提取被测方法，先建立失败夹具，再驱动实现。
"""
import ast
import asyncio
import importlib.util
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class Logger:
    def __getattr__(self, name):
        return lambda *a, **k: None


def extract_class_method(path, class_name, method_name, namespace):
    tree = ast.parse(Path(path).read_text(encoding='utf-8'))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name)
    method = next(n for n in cls.body
                  if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == method_name)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[])),
                 '<actual>', 'exec'), namespace)
    return namespace[method_name]


def recorder_case():
    """P0-2: 过阈值的当前块必须拼在 cache 之后入队，不能漏掉。"""
    src = ROOT / 'core/client/audio/recorder.py'
    ns = {'asyncio': asyncio, 'uuid': types.SimpleNamespace(uuid1=lambda: 'task-1'),
          'np': __import__('numpy'), 'base64': __import__('base64'),
          'AudioMessage': lambda **kw: types.SimpleNamespace(**kw),
          'Config': types.SimpleNamespace(save_audio=False, threshold=1.0,
                                          mic_seg_duration=15.0, mic_seg_overlap=2.0,
                                          context='', language='auto'),
          'console': types.SimpleNamespace(print=lambda *a, **k: None),
          'logger': types.SimpleNamespace(error=lambda *a, **k: print('RECORDER ERROR', a),
                                          debug=lambda *a, **k: None, warning=lambda *a, **k: None,
                                          info=lambda *a, **k: None)}

    import numpy as _np
    def to_16k_float(data):
        array = _np.asarray(data, dtype=_np.float32)
        if array.ndim == 1:
            array = array.reshape(-1, 1)
        use = array.shape[0] - (array.shape[0] % 3)
        if use:
            array = array[:use].reshape(-1, 3, array.shape[1]).mean(axis=1)
        return _np.mean(array, axis=1).astype(_np.float32).tobytes()
    ns['to_16k_float'] = to_16k_float

    fn = extract_class_method(src, 'AudioRecorder', 'record_and_send', ns)

    class Queue:
        def __init__(self):
            self.items = []
        async def get(self):
            return self.items.pop(0) if self.items else None
        def task_done(self):
            pass

    queue = Queue()
    # begin 在 0s；cache 有两块；data 在 2s（过阈值）带当前块
    np = __import__('numpy')
    queue.items = [
        {'type': 'begin', 'time': 0.0, 'data': None},
        {'type': 'data', 'time': 0.5, 'data': np.ones((3, 2), dtype='float32') * 1},
        {'type': 'data', 'time': 0.7, 'data': np.ones((3, 2), dtype='float32') * 2},
        {'type': 'data', 'time': 2.0, 'data': np.ones((3, 2), dtype='float32') * 3},
        {'type': 'finish', 'time': 2.1, 'data': None},
    ]
    messages = []
    class WS:
        @property
        def is_connected(self):
            return True
        async def send(self, message):
            messages.append(message)
            return True
    state = types.SimpleNamespace(queue_in=queue, pop_audio_file=lambda tid: None,
                                  register_audio_file=lambda *a: None,
                                  register_pending=lambda *a, **k: None,
                                  current_generation=1)
    obj = types.SimpleNamespace(app=types.SimpleNamespace(state=state, ws=WS()),
                                task_id=None, _file_manager=None, _start_time=0.0,
                                _duration=0.0, _cache=[], _ws_manager=WS(), state=state,
                                generation=None, _send_failed=False, _failure_reason='')
    async def send_message(message):
        await obj.app.ws.send(message)
    obj._send_message = send_message

    # 替换 create_task：收集 coroutine 后一次性 await，避免调度竞态
    real_create_task = asyncio.create_task
    pending = []
    def collect(coro):
        pending.append(coro)
        return None
    asyncio.create_task = collect
    async def drive():
        await fn(obj)
        if pending:
            await asyncio.gather(*pending)
    try:
        asyncio.run(drive())
    finally:
        asyncio.create_task = real_create_task

    import base64
    import numpy as np
    data_frames = [m for m in messages if not m.is_final]
    assert len(data_frames) == 1, data_frames
    audio = np.frombuffer(base64.b64decode(data_frames[0].data), dtype=np.float32)
    # 原实现漏掉过阈值那块（值 3），期望 1,1,2,2,3,3（[::3] 平均 2 声道）
    assert set(np.unique(audio).tolist()) == {1.0, 2.0, 3.0}, audio.tolist()
    print('B_RECORDER_NO_DROP_OK: threshold-crossing chunk included')


def scheduler_case():
    """P1-1: TaskBuffer 必须公平轮转（先入先处理），不能总取最新 task。"""
    src = ROOT / 'core/server/worker/task_handler.py'
    ns = {'OrderedDict': __import__('collections').OrderedDict,
          'deque': __import__('collections').deque, 'logger': Logger(),
          'WorkerState': object}
    tree = ast.parse(Path(src).read_text(encoding='utf-8'))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'TaskBuffer')
    ns = {'OrderedDict': __import__('collections').OrderedDict,
          'deque': __import__('collections').deque, 'logger': Logger(),
          'WorkerState': object}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[cls], type_ignores=[])),
                 '<TaskBuffer>', 'exec'), ns)
    TaskBuffer = ns['TaskBuffer']
    state = types.SimpleNamespace(get_session=lambda *a: None, sessions={})
    b = TaskBuffer(state)
    t1 = types.SimpleNamespace(task_id='a', socket_id='s', type='mic')
    t2 = types.SimpleNamespace(task_id='b', socket_id='s', type='mic')
    b.enqueue(t1)
    b.enqueue(t2)
    first, second = b.pop(), b.pop()
    assert first.task_id == 'a' and second.task_id == 'b', (first.task_id, second.task_id)
    print('B_SCHEDULER_FIFO_OK: first-in task processed first')


def device_failure_case():
    """P1-2: 真实静音不等于设备坏；只有状态/端点信号才标 capture_interrupted。"""
    src = ROOT / 'core/client/audio/stream.py'
    tree = ast.parse(src.read_text(encoding='utf-8'))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'AudioStreamManager')
    method = next(n for n in cls.body
                  if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == '_audio_callback')
    ns = {'np': __import__('numpy'), 'time': __import__('time'),
          'sd': types.SimpleNamespace(CallbackFlags=object),
          'SOUND_PEAK_THRESHOLD': 1e-4, 'SILENT_BLOCK_MIN': 20,
          'Logger': Logger, 'logger': Logger(), 'asyncio': asyncio,
          'console': types.SimpleNamespace(print=lambda *a, **k: None)}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[])),
                 '<callback>', 'exec'), ns)
    fn = ns['_audio_callback']

    zeros = __import__('numpy').zeros((8, 1), dtype='float32')
    state = types.SimpleNamespace(recording=False)  # 刚松手：原实现会据整段静音判设备失效
    obj = types.SimpleNamespace(
        app=types.SimpleNamespace(loop=None), state=state,
        _last_cb_ts=0.0, _was_recording=True, _rec_blocks=20,
        _rec_zero_blocks=20, _rec_had_sound=False, _dead_audio=False,
    )
    # 明确数字静音、无 overflow 状态：不应判设备失效
    fn(obj, zeros, len(zeros), None, None)
    assert obj._dead_audio is False, '静音不等于设备坏'

    print('B_DEVICE_SILENCE_OK: silence alone does not mark device failure')


def audio_file_transaction_case():
    """P0-2: 音频文件不得覆盖同名；finish 后要确认可读/样本数。"""
    src = ROOT / 'core/client/audio/file_manager.py'
    tree = ast.parse(src.read_text(encoding='utf-8'))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'AudioFileManager')

    ns = {
        're': __import__('re'), 'shutil': types.SimpleNamespace(which=lambda x: None),
        'tempfile': __import__('tempfile'), 'time': __import__('time'),
        'wave': __import__('wave'), 'makedirs': __import__('os').makedirs,
        'json': __import__('json'), 'os': __import__('os'),
        'uuid': __import__('uuid'),
        'Path': Path, 'Popen': type('FakePopen', (), {}), 'PIPE': -1, 'DEVNULL': -3,
        'Optional': __import__('typing').Optional, 'Tuple': __import__('typing').Tuple,
        'Union': __import__('typing').Union, 'np': __import__('numpy'),
        'Config': types.SimpleNamespace(audio_name_len=20),
        'logger': Logger(), 'AudioWriter': object, 'SAMPLE_RATE': 48000,
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=[cls], type_ignores=[])),
                 '<AudioFileManager>', 'exec'), ns)
    AudioFileManager = ns['AudioFileManager']

    assert hasattr(AudioFileManager, 'publish_wav'), '缺少可校验的 WAV 发布入口'

    mgr = AudioFileManager()
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        import os
        old = os.getcwd()
        os.chdir(td)
        try:
            path, handle = mgr.create(1, __import__('time').time())
            data = __import__('numpy').zeros((4800, 1), dtype='float32')
            mgr.write(data)
            mgr.finish()
            published = mgr.publish_wav()
            assert published is not None and Path(published).exists()
            with __import__('wave').open(str(published), 'r') as w:
                assert w.getnframes() == 4800
        finally:
            os.chdir(old)
    print('B_AUDIO_FILE_TRANSACTION_OK: wav publish is verifiable')


def pending_ownership_case():
    """P0-4: ClientState 必须有 pending 所有权与终态 tombstone。"""
    # 只加载 dataclass 模块，不拉 rich/websockets 等依赖
    src = ROOT / 'core/client/state.py'
    tree = ast.parse(src.read_text(encoding='utf-8'))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'ClientState')

    # 桩掉 dataclass 字段外部依赖，直接 exec 类定义
    ns = {
        'dataclass': __import__('dataclasses').dataclass,
        'field': __import__('dataclasses').field,
        'asyncio': asyncio,
        'time': __import__('time'),
        'Path': Path,
        'TYPE_CHECKING': False,
        'Optional': __import__('typing').Optional,
        'Dict': __import__('typing').Dict,
        'Any': __import__('typing').Any,
        'console': types.SimpleNamespace(print=lambda *a, **k: None),
        'logger': Logger(),
        'sd': types.SimpleNamespace(InputStream=object),
        'WebSocketClientProtocol': object, 'CapsWriterClient': object,
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=[cls], type_ignores=[])),
                 '<ClientState>', 'exec'), ns)
    ClientState = ns['ClientState']

    state = ClientState()
    assert hasattr(state, 'pending_tasks'), 'ClientState 缺少 pending_tasks 所有权'
    assert hasattr(state, 'final_tombstones'), 'ClientState 缺少终态去重 tombstone'

    state.register_pending('task-1', generation=1, window_id='win-A')
    assert state.owns_task('task-1', generation=1), 'pending 注册后应拥有该任务'
    assert not state.owns_task('task-1', generation=2), '旧 generation 不应拥有新任务'
    assert state.consume_final('task-1', generation=1) is True, '首次终态应消费成功'
    assert state.consume_final('task-1', generation=1) is False, '重复终态应被拒绝'
    print('B_PENDING_OWNERSHIP_OK: pending/tombstone enforce at-most-once final')


if __name__ == '__main__':
    recorder_case()
    scheduler_case()
    pending_ownership_case()
    device_failure_case()
    audio_file_transaction_case()
    print('ALL_B_TESTS_OK')
