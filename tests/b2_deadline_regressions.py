# coding: utf-8
"""B2 批定向回归：会话 deadline（单调钟）/ 取消 / 断线端到端契约。

纯逻辑 + 假对象，不建立真实网络连接。按 TDD 先证红灯，再驱动实现：
- deadline 预算一律走 time.monotonic，不能用 time.time（墙钟回拨会放大预算）
- 松手 30 秒仍未终态：立即终结本地尝试，迟到结果零交付
- 取消后本地尝试立即失效，迟到结果零交付
- 连接代次变化后，旧连接结果不能改动新连接的 pending
- 一次发送失败 → 整个尝试失效（不再续发后续帧）
- 文件上传/解码停滞 15 秒、回执停滞 60 秒
"""
import ast
import asyncio
import importlib.util
import sys
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class Logger:
    def __getattr__(self, name):
        return lambda *a, **k: None


class FakeConsole:
    def __init__(self):
        self.lines = []

    def print(self, *a, **k):
        self.lines.append(' '.join(str(x) for x in a))

    def line(self, *a, **k):
        pass


def stub_pkg(name, path=None, **attrs):
    mod = types.ModuleType(name)
    if path is not None:
        mod.__path__ = [str(path)]
    for key, value in attrs.items():
        setattr(mod, key, value)
    sys.modules[name] = mod
    return mod


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f'无法加载模块: {name} ({path})')
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def set_attr(mod, name, value):
    """给桩模块挂属性（用 setattr 避免静态检查对 ModuleType 动态属性报错）。"""
    setattr(mod, name, value)


def extract_class_method(path, class_name, method_name, namespace):
    tree = ast.parse(Path(path).read_text(encoding='utf-8'))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name)
    method = next(n for n in cls.body
                  if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == method_name)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[])),
                 '<actual>', 'exec'), namespace)
    return namespace[method_name]


class FakeClock:
    """只提供 monotonic；任何 time.time() 调用都会直接炸掉。"""

    def __init__(self, start=1000.0):
        self.t = start
        self.time_calls = 0

    def monotonic(self):
        return self.t

    def time(self):
        self.time_calls += 1
        raise AssertionError('deadline 必须用 time.monotonic，不能用 time.time')


class AudioFileManagerStub:
    def __init__(self, *a, **k):
        pass

    def rename(self, *a, **k):
        return None


class FakeOutput:
    def __init__(self):
        self.calls = []

    async def output(self, text, paste=False):
        self.calls.append(text)


class FakeDiary:
    def __init__(self):
        self.writes = []

    def write(self, *a):
        self.writes.append(a)


class FakeHotword:
    def get_phoneme_corrector(self):
        return types.SimpleNamespace(
            correct=lambda text, k=10: types.SimpleNamespace(
                text=text, matches=[], similars=[]))

    def get_rule_corrector(self):
        return types.SimpleNamespace(substitute=lambda text: text)


class FakeWS:
    """send/receive 可配置为挂起；sent 记录实际尝试过的帧。"""

    def __init__(self, fail_send=False, hang_send=False, hang_receive=False):
        self.fail_send = fail_send
        self.hang_send = hang_send
        self.hang_receive = hang_receive
        self.sent = []
        self.send_calls = 0

    @property
    def is_connected(self):
        return True

    async def send(self, message):
        self.send_calls += 1
        if self.hang_send:
            await asyncio.sleep(3600)
        self.sent.append(message)
        return not self.fail_send

    async def receive(self):
        if self.hang_receive:
            await asyncio.sleep(3600)
        return None


class YieldingQueue(asyncio.Queue):
    """每次 get 先让出一次事件循环，模拟真实录音块之间的时间间隔。"""

    async def get(self):
        await asyncio.sleep(0)
        return await super().get()


class FakeProc:
    def __init__(self, stdout):
        self.stdout = stdout
        self.stderr = None
        self.returncode = None
        self.terminated = False
        self.killed = False

    async def wait(self):
        self.returncode = 0
        return 0

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


class HangStdout:
    async def read(self, n):
        await asyncio.sleep(3600)


def build_runtime():
    """按真实源码加载被测模块；外部依赖全部用轻量桩替换。"""
    import core.protocol as protocol  # 真实协议（纯 dataclass）

    stub_pkg('core.client', ROOT / 'core' / 'client', logger=Logger())

    audio_pkg = stub_pkg('core.client.audio', ROOT / 'core' / 'client' / 'audio', logger=Logger())
    fm = types.ModuleType('core.client.audio.file_manager')
    set_attr(fm, 'AudioFileManager', AudioFileManagerStub)
    sys.modules['core.client.audio.file_manager'] = fm
    set_attr(audio_pkg, 'AudioFileManager', AudioFileManagerStub)

    conn_pkg = stub_pkg('core.client.connection', ROOT / 'core' / 'client' / 'connection',
                        logger=Logger())
    set_attr(conn_pkg, 'WebSocketManager', object)

    cfg = types.ModuleType('config_client')
    set_attr(cfg, 'ClientConfig', types.SimpleNamespace(
        addr='127.0.0.1', port='6016',
        save_audio=False, audio_name_len=20,
        threshold=1.0,
        mic_seg_duration=15.0, mic_seg_overlap=2.0,
        context='', language='auto',
        file_seg_duration=15.0, file_seg_overlap=2.0,
        traditional_convert=False, traditional_locale='zh-hant',
        hot=False, hot_rule=False,
        llm_enabled=False,
        paste=False, paste_apps=[], enter_apps=[],
        file_save_merge=True, file_save_txt=True, file_save_json=True, file_save_srt=True,
    ))
    sys.modules['config_client'] = cfg

    state_mod = load_module('core.client.state', ROOT / 'core' / 'client' / 'state.py')
    set_attr(state_mod, 'console', FakeConsole())

    deadline_mod = load_module('core.client.deadline', ROOT / 'core' / 'client' / 'deadline.py')

    recorder_mod = load_module('core.client.audio.recorder',
                               ROOT / 'core' / 'client' / 'audio' / 'recorder.py')
    set_attr(recorder_mod, 'console', FakeConsole())

    ws_mod = load_module('core.client.connection.websocket_manager',
                         ROOT / 'core' / 'client' / 'connection' / 'websocket_manager.py')
    set_attr(ws_mod, 'console', FakeConsole())

    shortcut_pkg = stub_pkg('core.client.shortcut', ROOT / 'core' / 'client' / 'shortcut',
                            logger=Logger())
    tools_pkg = stub_pkg('core.tools', ROOT / 'core' / 'tools')
    my_status = types.ModuleType('core.tools.my_status')

    class Status:
        def __init__(self, *a, **k):
            self.started = False

        def start(self):
            self.started = True

        def stop(self):
            self.started = False

    set_attr(my_status, 'Status', Status)
    sys.modules['core.tools.my_status'] = my_status
    task_mod = load_module('core.client.shortcut.task',
                           ROOT / 'core' / 'client' / 'shortcut' / 'task.py')
    set_attr(task_mod, 'logger', Logger())

    transcribe_pkg = stub_pkg('core.client.transcribe', ROOT / 'core' / 'client' / 'transcribe',
                              logger=Logger())
    media = types.ModuleType('core.client.transcribe.media_tool')

    class MediaTool:
        @staticmethod
        async def get_audio_duration(file):
            return 0.0

        @staticmethod
        def build_ffmpeg_cmd(file):
            return ['ffmpeg']

    set_attr(media, 'MediaTool', MediaTool)
    sys.modules['core.client.transcribe.media_tool'] = media
    result_handler = types.ModuleType('core.client.transcribe.result_handler')

    class ResultHandler:
        calls = []

        @staticmethod
        def save_results(file, message):
            ResultHandler.calls.append((file, message))
            return 'saved'

    set_attr(result_handler, 'ResultHandler', ResultHandler)
    sys.modules['core.client.transcribe.result_handler'] = result_handler
    token_sync = types.ModuleType('core.tools.token_sync')
    set_attr(token_sync, 'sync_tokens_from_text', lambda *a, **k: None)
    sys.modules['core.tools.token_sync'] = token_sync
    file_mod = load_module('core.client.transcribe.file_transcriber',
                           ROOT / 'core' / 'client' / 'transcribe' / 'file_transcriber.py')
    set_attr(file_mod, 'console', FakeConsole())

    output_pkg = stub_pkg('core.client.output', ROOT / 'core' / 'client' / 'output',
                          logger=Logger())
    text_output = types.ModuleType('core.client.output.text_output')

    class TextOutput:
        @staticmethod
        def strip_punc(text):
            return text

    set_attr(text_output, 'TextOutput', TextOutput)
    sys.modules['core.client.output.text_output'] = text_output
    window = types.ModuleType('core.tools.window_detector')
    set_attr(window, 'get_active_window_info', lambda: {'process_name': ''})
    set_attr(window, 'window_signature', lambda info: '')
    sys.modules['core.tools.window_detector'] = window
    keyboard = types.ModuleType('keyboard')
    set_attr(keyboard, 'press_and_release', lambda key: None)
    set_attr(keyboard, '_pressed_events', {})
    sys.modules['keyboard'] = keyboard
    udp_pkg = stub_pkg('core.client.udp', ROOT / 'core' / 'client' / 'udp')
    udp = types.ModuleType('core.client.udp.udp_broadcaster')
    set_attr(udp, 'sent', [])
    set_attr(udp, 'broadcast_output_udp', lambda text: udp.sent.append(text))
    sys.modules['core.client.udp.udp_broadcaster'] = udp
    zhconv = types.ModuleType('core.tools.zhconv')
    set_attr(zhconv, 'convert', lambda text, locale: text)
    sys.modules['core.tools.zhconv'] = zhconv
    llm_pkg = stub_pkg('core.client.llm', ROOT / 'core' / 'client' / 'llm')
    llm_md = types.ModuleType('core.client.llm.llm_write_md')
    set_attr(llm_md, 'write_llm_md', lambda *a, **k: None)
    sys.modules['core.client.llm.llm_write_md'] = llm_md
    ui_pkg = stub_pkg('core.ui', ROOT / 'core' / 'ui')
    win_notify = types.ModuleType('core.ui.win_notify')
    set_attr(win_notify, 'show_asr_error_notification', lambda err: None)
    sys.modules['core.ui.win_notify'] = win_notify
    rp_mod = load_module('core.client.output.result_processor',
                         ROOT / 'core' / 'client' / 'output' / 'result_processor.py')
    set_attr(rp_mod, 'console', FakeConsole())
    _ = output_pkg, udp_pkg, llm_pkg, ui_pkg, shortcut_pkg, transcribe_pkg, tools_pkg

    return types.SimpleNamespace(
        protocol=protocol, state=state_mod, deadline=deadline_mod,
        recorder=recorder_mod, ws=ws_mod, task=task_mod,
        file=file_mod, rp=rp_mod, udp=udp,
    )


def frame(protocol, task_id, text='', generation=None, status='ok', is_final=True, error=''):
    data = dict(task_id=task_id, is_final=is_final, duration=1.0,
                time_start=1.0, time_submit=2.0, time_complete=3.0,
                text=text, error=error, status=status, generation=generation)
    return protocol.RecognitionMessage.from_dict(data)


def make_processor(rp_mod, state, output):
    app = types.SimpleNamespace(
        state=state, ws=None, hotword=FakeHotword(), output=output,
        diary=FakeDiary(), llm=None)
    return rp_mod.ResultProcessor(app)


def reset_udp(runtime):
    """UDP 旁路是进程级累加器：每个用例开始前清空，避免跨用例串味。"""
    runtime.udp.sent.clear()


def deadline_monotonic_case(deadline_mod):
    """预算只能走单调钟；假 time 对象没有 time()，用错就 AttributeError。"""
    assert deadline_mod.CONNECT_DEADLINE == 5.0
    assert deadline_mod.FRAME_SEND_DEADLINE == 3.0
    assert deadline_mod.MIC_TERMINAL_DEADLINE == 30.0
    assert deadline_mod.FILE_STALL_DEADLINE == 15.0
    assert deadline_mod.FILE_RECEIPT_DEADLINE == 60.0

    original = deadline_mod.time
    clock = FakeClock(1000.0)
    deadline_mod.time = clock
    try:
        budget = deadline_mod.Deadline(5.0)
        assert budget.remaining() == 5.0
        clock.t += 2.0
        assert budget.remaining() == 3.0
        assert budget.expired() is False
        clock.t += 3.0
        assert budget.expired() is True
        assert deadline_mod.now() == 1005.0
    finally:
        deadline_mod.time = original
    assert clock.time_calls == 0
    print('B2_DEADLINE_MONOTONIC_OK: budgets use time.monotonic, never time.time')


async def connect_deadline_case(runtime):
    """连接/握手 5 秒预算：服务端不响应时不能无限挂起。"""
    ws_mod = runtime.ws
    state = runtime.state.ClientState()
    app = types.SimpleNamespace(state=state, loop=None)
    mgr = ws_mod.WebSocketManager(app)

    original_connect = ws_mod.websockets.connect

    async def hang(**kwargs):
        await asyncio.sleep(3600)

    ws_mod.websockets.connect = hang
    old_deadline = ws_mod.CONNECT_DEADLINE
    ws_mod.CONNECT_DEADLINE = 0.05
    try:
        started = time.monotonic()
        ok = await asyncio.wait_for(mgr.connect(), timeout=1.0)
        elapsed = time.monotonic() - started
    finally:
        ws_mod.websockets.connect = original_connect
        ws_mod.CONNECT_DEADLINE = old_deadline
    assert ok is False, ok
    assert elapsed < 0.5, elapsed
    print('B2_CONNECT_DEADLINE_OK: handshake capped by monotonic budget')


async def send_deadline_case(runtime):
    """单帧上传 3 秒预算：send 挂起时必须失败并作废连接。"""
    ws_mod = runtime.ws
    state = runtime.state.ClientState()
    app = types.SimpleNamespace(state=state, loop=None)
    mgr = ws_mod.WebSocketManager(app)

    class HangingWS:
        closed = False

        async def send(self, payload):
            await asyncio.sleep(3600)

    state.websocket = HangingWS()
    message = runtime.protocol.AudioMessage(
        task_id='frame-task', source='mic', data='', is_final=False, time_start=0.0)

    old_deadline = ws_mod.FRAME_SEND_DEADLINE
    ws_mod.FRAME_SEND_DEADLINE = 0.05
    try:
        started = time.monotonic()
        ok = await asyncio.wait_for(mgr.send(message), timeout=1.0)
        elapsed = time.monotonic() - started
    finally:
        ws_mod.FRAME_SEND_DEADLINE = old_deadline
    assert ok is False, ok
    assert elapsed < 0.5, elapsed
    assert state.websocket is None, '单帧超时后连接必须作废'
    print('B2_FRAME_SEND_DEADLINE_OK: one stalled frame fails the send, connection dropped')


async def terminal_timeout_case(runtime):
    """松手 30 秒预算：超时立即终结本地尝试，迟到终帧零交付。"""
    reset_udp(runtime)
    deadline_mod = runtime.deadline
    state = runtime.state.ClientState()
    state.begin_connection()
    state.register_pending('timeout-task', 1)

    original = deadline_mod.time
    clock = FakeClock(2000.0)
    deadline_mod.time = clock

    async def fake_sleep(seconds):
        clock.t += seconds

    try:
        outcome = await deadline_mod.await_terminal(
            state, 'timeout-task', 1, seconds=30.0, sleep=fake_sleep, poll=1.0)
    finally:
        deadline_mod.time = original

    assert outcome == 'timeout', outcome
    assert 'timeout-task' not in state.pending_tasks
    assert state.attempt_outcomes.get('timeout-task') == 'timeout', state.attempt_outcomes

    output = FakeOutput()
    proc = make_processor(runtime.rp, state, output)
    await proc._handle_message(frame(runtime.protocol, 'timeout-task',
                                     text='迟到的结果', generation=1))
    assert output.calls == [], output.calls
    assert runtime.udp.sent == [], runtime.udp.sent
    print('B2_TERMINAL_TIMEOUT_OK: 30s release budget finalizes locally with zero delivery')


async def cancel_late_result_case(runtime):
    """取消即刻撤销本地所有权；迟到结果回来时已无处交付。"""
    reset_udp(runtime)
    state = runtime.state.ClientState()
    state.begin_connection()
    state.register_pending('cancel-task', 1)
    state.register_audio_file('cancel-task', Path('cancel.wav'))

    cancelled = []
    status = types.SimpleNamespace(stop=lambda: None)
    task_obj = types.SimpleNamespace(
        is_recording=True,
        state=state,
        _status=status,
        task=types.SimpleNamespace(cancel=lambda: cancelled.append(True)),
        recorder=types.SimpleNamespace(task_id='cancel-task'),
        shortcut=types.SimpleNamespace(key='caps_lock'),
    )
    runtime.task.ShortcutTask.cancel(task_obj)

    assert 'cancel-task' not in state.pending_tasks, '取消后所有权必须立即撤销'
    assert state.attempt_outcomes.get('cancel-task') == 'cancelled', state.attempt_outcomes
    assert cancelled == [True]

    output = FakeOutput()
    proc = make_processor(runtime.rp, state, output)
    await proc._handle_message(frame(runtime.protocol, 'cancel-task',
                                     text='取消后迟到结果', generation=1))
    assert output.calls == [], output.calls
    assert runtime.udp.sent == [], runtime.udp.sent
    print('B2_CANCEL_LATE_RESULT_OK: cancel invalidates immediately; late final delivers nothing')


async def disconnect_generation_case(runtime):
    """连接代次变化：旧代次结果不能清/改新连接的 pending。"""
    reset_udp(runtime)
    state = runtime.state.ClientState()
    state.begin_connection()                 # 连接代次 1
    state.register_pending('old-task', 1)
    assert state.connection_generation == 1

    state.begin_connection()                 # 新连接：代次 2，旧尝试作废
    state.register_pending('new-task', 2)
    state.register_audio_file('new-task', Path('new.wav'))
    new_entry = state.pending_tasks['new-task']

    assert state.connection_generation == 2
    assert 'old-task' not in state.pending_tasks
    assert state.attempt_outcomes.get('old-task') == 'disconnected', state.attempt_outcomes

    output = FakeOutput()
    proc = make_processor(runtime.rp, state, output)

    # 旧连接的迟到终帧：既不交付，也不能碰新连接的 pending / 音频文件
    await proc._handle_message(frame(runtime.protocol, 'old-task',
                                     text='旧连接的旧结果', generation=1))
    assert output.calls == [], output.calls
    assert runtime.udp.sent == [], runtime.udp.sent
    assert state.pending_tasks['new-task'] == new_entry, '旧结果不得改写新 pending'
    assert state.owns_task('new-task', 2), '新连接的任务仍归新连接所有'
    assert state.audio_files.get('new-task') == Path('new.wav')
    assert ('old-task', 1) not in state.final_tombstones

    # 新连接的终帧正常交付
    await proc._handle_message(frame(runtime.protocol, 'new-task',
                                     text='新结果', generation=2))
    assert output.calls == ['新结果'], output.calls
    print('B2_DISCONNECT_GENERATION_OK: old-generation finals cannot touch new pending')


async def send_failure_invalidates_case(runtime):
    """一次发送失败 = 整个尝试失效：停发后续帧，终帧不再发送。"""
    import numpy as np

    reset_udp(runtime)
    state = runtime.state.ClientState()
    state.current_generation = 1
    queue = YieldingQueue()
    state.queue_in = queue
    for item in [
        {'type': 'begin', 'time': 0.0, 'data': None},
        {'type': 'data', 'time': 2.0, 'data': np.ones((3, 1), dtype=np.float32)},
        {'type': 'data', 'time': 3.0, 'data': np.ones((3, 1), dtype=np.float32)},
        {'type': 'finish', 'time': 3.1, 'data': None},
    ]:
        queue.put_nowait(item)

    fake_ws = FakeWS(fail_send=True)
    app = types.SimpleNamespace(state=state, ws=fake_ws, loop=None)
    recorder = runtime.recorder.AudioRecorder(app)

    await recorder.record_and_send()
    for _ in range(6):
        await asyncio.sleep(0)

    task_id = recorder.task_id
    assert task_id, '录音任务必须生成 task_id'
    assert state.attempt_outcomes.get(task_id) == 'send_failed', state.attempt_outcomes
    assert task_id not in state.pending_tasks
    assert fake_ws.send_calls == 1, f'失败后不得续发：{fake_ws.send_calls}'

    output = FakeOutput()
    proc = make_processor(runtime.rp, state, output)
    await proc._handle_message(frame(runtime.protocol, task_id,
                                     text='发送失败后的迟到结果', generation=1))
    assert output.calls == [], output.calls
    assert runtime.udp.sent == [], runtime.udp.sent
    print('B2_SEND_FAILURE_INVALIDATES_OK: first send failure invalidates the whole attempt')


def launch_registers_pending_case(runtime):
    """launch 同步登记 pending：取消发生在录音协程启动前也能立即撤销。"""
    calls = []
    scheduled = []

    class FakeRecorder:
        def __init__(self):
            self.task_id = None
            self.generation = None

        async def record_and_send(self):
            return None

    recorder = FakeRecorder()

    async def queue_put(item):
        return None

    class FakeState:
        def __init__(self):
            self.current_generation = 0
            self.queue_in = types.SimpleNamespace(put=queue_put)

        def register_pending(self, task_id, generation, window_id=''):
            calls.append((task_id, generation))
            return True

        def start_recording(self, start_time):
            pass

    fake_self = types.SimpleNamespace(
        shortcut=types.SimpleNamespace(key='caps_lock'),
        state=FakeState(),
        _generation=0,
        is_recording=False,
        _status=types.SimpleNamespace(start=lambda: None),
        app=types.SimpleNamespace(loop=object()),
        _get_recorder=lambda: recorder,
    )

    namespace = {
        'asyncio': types.SimpleNamespace(
            run_coroutine_threadsafe=lambda coro, loop: scheduled.append(coro)),
        'time': time,
        'uuid': types.SimpleNamespace(uuid1=lambda: 'launch-task'),
        'logger': Logger(),
        # P0-4：launch 现在会捕获窗口签名，测试桩提供同签名函数
        'get_active_window_info': lambda: {},
        'window_signature': lambda info: '',
    }
    launch = extract_class_method(ROOT / 'core' / 'client' / 'shortcut' / 'task.py',
                                  'ShortcutTask', 'launch', namespace)
    launch(fake_self)

    assert recorder.task_id == 'launch-task', recorder.task_id
    assert recorder.generation == 1, recorder.generation
    assert calls == [('launch-task', 1)], calls
    for coro in scheduled:
        if asyncio.iscoroutine(coro):
            coro.close()
    print('B2_LAUNCH_REGISTERS_PENDING_OK: pending exists before recorder coroutine runs')


async def file_deadline_case(runtime):
    """文件上传/解码停滞 15 秒、回执停滞 60 秒：必须失败收场，不能无限等。"""
    file_mod = runtime.file

    # 解码停滘（stdout.read 完全不返回）
    transcriber = file_mod.FileTranscriber.__new__(file_mod.FileTranscriber)
    transcriber.app = types.SimpleNamespace(ws=FakeWS())
    transcriber.file = Path('demo.mp3')
    transcriber.task_id = 'file-task'
    transcriber._audio_duration = 1.0
    proc = FakeProc(HangStdout())

    async def fake_create(*a, **k):
        return proc

    original_create = file_mod.asyncio.create_subprocess_exec
    old_stall = file_mod.FILE_STALL_DEADLINE
    file_mod.asyncio.create_subprocess_exec = fake_create
    file_mod.FILE_STALL_DEADLINE = 0.05
    try:
        sent = await asyncio.wait_for(transcriber.send(), timeout=1.0)
    finally:
        file_mod.asyncio.create_subprocess_exec = original_create
        file_mod.FILE_STALL_DEADLINE = old_stall
    assert sent is False, sent
    assert transcriber.app.ws.sent == [], '解码停滞时不得发送任何帧'
    assert proc.terminated or proc.returncode is not None

    # 回执停滞（receive 完全不返回）
    hanging = file_mod.FileTranscriber.__new__(file_mod.FileTranscriber)
    hanging.app = types.SimpleNamespace(ws=FakeWS(hang_receive=True))
    hanging.file = Path('demo.mp3')
    hanging.task_id = 'file-task'
    old_receipt = file_mod.FILE_RECEIPT_DEADLINE
    file_mod.FILE_RECEIPT_DEADLINE = 0.05
    try:
        status = await asyncio.wait_for(hanging.receive(), timeout=1.0)
    finally:
        file_mod.FILE_RECEIPT_DEADLINE = old_receipt
    assert status == 'error', status
    print('B2_FILE_DEADLINE_OK: decode stall and receipt stall both terminate')


def run_case(name, func, *args):
    """跑一个用例；失败只记账不中断，便于一次跑完看到全部红灯。"""
    try:
        func(*args)
        return True
    except Exception as e:
        failures.append((name, f'{type(e).__name__}: {e}'))
        print(f'B2_FAIL {name}: {type(e).__name__}: {e}')
        return False


def run_async_case(name, coro_func, *args):
    try:
        asyncio.run(coro_func(*args))
        return True
    except Exception as e:
        failures.append((name, f'{type(e).__name__}: {e}'))
        print(f'B2_FAIL {name}: {type(e).__name__}: {e}')
        return False


failures: list = []


def main():
    runtime = build_runtime()
    run_case('deadline_monotonic', deadline_monotonic_case, runtime.deadline)
    run_case('launch_registers_pending', launch_registers_pending_case, runtime)
    run_async_case('connect_deadline', connect_deadline_case, runtime)
    run_async_case('send_deadline', send_deadline_case, runtime)
    run_async_case('terminal_timeout', terminal_timeout_case, runtime)
    run_async_case('cancel_late_result', cancel_late_result_case, runtime)
    run_async_case('disconnect_generation', disconnect_generation_case, runtime)
    run_async_case('send_failure_invalidates', send_failure_invalidates_case, runtime)
    run_async_case('file_deadline', file_deadline_case, runtime)
    if failures:
        print(f'B2_FAILED {len(failures)} case(s):')
        for name, reason in failures:
            print(f'  - {name}: {reason}')
        raise SystemExit(1)
    print('ALL_B2_DEADLINE_TESTS_OK')


if __name__ == '__main__':
    main()
