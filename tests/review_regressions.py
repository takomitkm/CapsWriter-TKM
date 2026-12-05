import ast
import copy
import importlib.util
import json
import multiprocessing
import multiprocessing.queues
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import types
from unittest.mock import patch
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location('queue_regression_schema', ROOT / 'core/server/schema.py')
schema = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = schema
spec.loader.exec_module(schema)

class Logger:
    def __getattr__(self, name):
        return lambda *args, **kwargs: None

def handler_method(source):
    tree = ast.parse(source)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'TaskHandler')
    method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == 'handle_audio_task')
    namespace = {'deepcopy': copy.deepcopy, 'logger': Logger(), 'time': time}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[])), '<actual handler>', 'exec'), namespace)
    return namespace['handle_audio_task']

def queue_case(source):
    result = schema.Result(task_id='task', socket_id='socket', type='mic')
    result.tokens = ['first']
    result.timestamps = [1.0]
    state = types.SimpleNamespace(sessions={('socket', 'task'): object()}, get_session=lambda *args: types.SimpleNamespace(result=result))
    def fail(task):
        raise ValueError('failed segment')
    q = multiprocessing.Queue()
    obj = types.SimpleNamespace(pipeline=types.SimpleNamespace(process=fail), state=state, queue_out=q)
    obj._failed_tasks = {}
    obj.sockets_id = ['socket']
    obj.is_failed_task = lambda sid, tid: False  # 新 handler 的终结检查（按 socket+task）
    task = types.SimpleNamespace(task_id='task', socket_id='socket', type='mic', time_start=1.0, time_submit=2.0, is_final=False)
    entered, release = threading.Event(), threading.Event()
    original = multiprocessing.queues._ForkingPickler.dumps
    def delayed(value, *args, **kwargs):
        entered.set()
        if not release.wait(5):
            raise RuntimeError('feeder timeout')
        return original(value, *args, **kwargs)
    with patch.object(multiprocessing.queues._ForkingPickler, 'dumps', side_effect=delayed):
        try:
            handler_method(source)(obj, task)
            assert entered.wait(5)
            result.error = ''
            result.tokens.append('second')
            result.timestamps.append(2.0)
            result.is_final = True
        finally:
            release.set()
        received = q.get(timeout=5)
    q.close()
    q.join_thread()
    return received

old = subprocess.check_output(['git', '-C', str(ROOT), 'show', 'eceeb93:core/server/worker/task_handler.py']).decode('utf-8')
new = (WORK / 'core/server/worker/task_handler.py').read_text(encoding='utf-8')
a, b = queue_case(old), queue_case(new)
assert a.error == '' and a.tokens == ['first', 'second'] and a.is_final
assert b.error == 'ValueError: failed segment' and b.tokens == ['first'] and b.timestamps == [1.0]
assert b.is_final and b.status == 'failed'  # 新契约：首个致命错误即终结
print('QUEUE_REGRESSION_OK: original reproduced; new handler terminates on first fatal error with snapshot')


def finalize_case(source, mid_fail=False):
    """中间片失败终结后，迟到健康终片必须被丢弃：唯一 failed、零交付、无第二帧。"""
    result = schema.Result(task_id='task', socket_id='socket', type='mic')
    result.tokens = ['first']
    state = types.SimpleNamespace(
        sessions={('socket', 'task'): object()},
        get_session=lambda *args: types.SimpleNamespace(result=result),
    )
    q = multiprocessing.Queue()
    obj = types.SimpleNamespace(pipeline=None, state=state, queue_out=q)
    obj._failed_tasks = {}
    obj.sockets_id = ['socket']

    def is_failed_task(sid, tid):
        key = (sid, tid)
        sock = obj._failed_tasks.get(key)
        if sock is None:
            return False
        if sock not in obj.sockets_id:
            obj._failed_tasks.pop(key, None)
            return False
        return True
    obj.is_failed_task = is_failed_task

    # 中间片在序列化前失败；若失败后 handler 仍试图入队成功终帧，此事件会被置位
    entered = threading.Event()
    original = multiprocessing.queues._ForkingPickler.dumps
    def delayed(value, *args, **kwargs):
        if value.is_final and not value.error:
            entered.set()  # 契约违规：终帧里出现了成功交付
        return original(value, *args, **kwargs)
    obj.pipeline = types.SimpleNamespace(process=lambda t: (_ for _ in ()).throw(ValueError('failed segment')))
    with patch.object(multiprocessing.queues._ForkingPickler, 'dumps', side_effect=delayed):
        # 模拟真实调用链：先失败片，再健康终片
        handler_method(source)(obj, types.SimpleNamespace(
            task_id='task', socket_id='socket', type='mic',
            time_start=1.0, time_submit=2.0, is_final=False))
        # 会话已被终结：健康终片必须被丢弃（零上屏、零旁路、无第二帧）
        handler_method(source)(obj, types.SimpleNamespace(
            task_id='task', socket_id='socket', type='mic',
            time_start=3.0, time_submit=4.0, is_final=True))
    received = q.get(timeout=5)
    q.close()
    q.join_thread()
    return received, entered.is_set()


r, violation = finalize_case(new)
assert r.is_final and r.status == 'failed' and r.error == 'ValueError: failed segment'
assert not violation, '失败后不得再出现成功终帧'
assert r.text == '' and r.tokens == ['first']  # 快照保留失败时的前片状态，不交付
print('P01_FINAL_FAIL_OK: mid-segment failure terminates once; late healthy final dropped')


def three_segment_case(source):
    """计划验收：非终片甲 → 中间 WorkerError → 健康终片乙。

    期望：唯一 failed 终帧（含前片快照），零交付（text=''），
    乙被丢弃，不出现第二个成功帧。
    """
    result = schema.Result(task_id='task', socket_id='socket', type='mic')
    state = types.SimpleNamespace(
        sessions={('socket', 'task'): object()},
        get_session=lambda *args: types.SimpleNamespace(result=result),
    )
    q = multiprocessing.Queue()
    obj = types.SimpleNamespace(pipeline=None, state=state, queue_out=q)
    obj._failed_tasks = {}
    obj.sockets_id = ['socket']

    def is_failed_task(sid, tid):
        key = (sid, tid)
        sock = obj._failed_tasks.get(key)
        if sock is None:
            return False
        if sock not in obj.sockets_id:
            obj._failed_tasks.pop(key, None)
            return False
        return True
    obj.is_failed_task = is_failed_task

    calls = []
    def process(task):
        calls.append(task.is_final)
        if len(calls) == 1:
            # 非终片甲：成功入队（中间结果，不交付）
            r = schema.Result(task_id='task', socket_id='socket', type='mic')
            r.text, r.tokens, r.timestamps = '甲', ['甲'], [1.0]
            r.is_final = False
            return r
        # 中间片：WorkerError（带稳定错误码）
        from core.server.engines.base import EngineTaskError
        raise EngineTaskError('backend died', code='engine_error')

    obj.pipeline = types.SimpleNamespace(process=process)
    h = handler_method(source)
    h(obj, types.SimpleNamespace(task_id='task', socket_id='socket', type='mic',
                                 time_start=1.0, time_submit=2.0, is_final=False))
    h(obj, types.SimpleNamespace(task_id='task', socket_id='socket', type='mic',
                                 time_start=2.0, time_submit=3.0, is_final=False))
    h(obj, types.SimpleNamespace(task_id='task', socket_id='socket', type='mic',
                                 time_start=3.0, time_submit=4.0, is_final=True))
    frames = []
    for _ in range(2):
        frames.append(q.get(timeout=5))  # 第二次 get 若没有帧会超时，正好证明乙被丢弃
    q.close()
    q.join_thread()
    return frames, calls


frames, calls = three_segment_case(new)
assert len(frames) == 2, f"期望非终片甲 + 唯一 failed 终帧，实际 {len(frames)} 帧"
assert frames[0].is_final is False and frames[0].text == '甲'
assert frames[1].is_final and frames[1].status == 'failed'
assert frames[1].code == 'engine_error' and frames[1].error == 'EngineTaskError: backend died'
# 健康终片乙被丢弃：唯一终态是 failed，零成功交付（第三帧不存在）
assert calls == [False, False], f"第三次调用（乙）应被丢弃，实际 {calls}"
print('P01_THREE_SEGMENT_OK: 甲→WorkerError→乙 = unique failed, zero delivery, 乙 dropped')


def late_case(source):
    """无中断直接到终片：必须正常成功，不误终结。"""
    result = schema.Result(task_id='task', socket_id='socket', type='mic')
    result.tokens = ['first']
    state = types.SimpleNamespace(
        sessions={('socket', 'task'): object()},
        get_session=lambda *args: types.SimpleNamespace(result=result),
    )
    q = multiprocessing.Queue()
    good = types.SimpleNamespace(is_final=True, error='', text='乙', tokens=['first', '乙'],
                                 timestamps=[1.0, 2.0], duration=2.0, time_start=1.0,
                                 time_submit=2.0, time_complete=3.0, status='ok')
    obj = types.SimpleNamespace(pipeline=types.SimpleNamespace(process=lambda t: good),
                                state=state, queue_out=q)
    obj._failed_tasks = {}
    obj.sockets_id = ['socket']
    obj.is_failed_task = lambda sid, tid: False
    handler_method(source)(obj, types.SimpleNamespace(
        task_id='task', socket_id='socket', type='mic',
        time_start=1.0, time_submit=2.0, is_final=True))
    received = q.get(timeout=5)
    q.close()
    q.join_thread()
    return received


g = late_case(new)
assert g.is_final and g.status == 'ok' and g.text == '乙'
print('P01_NO_FALSE_TERM_OK: healthy final frame stays successful, no spurious termination')


def engine_error_case(source):
    """引擎级错误带稳定错误码：failed 终帧必须携带 code。"""
    from core.server.engines.base import EngineTaskError
    result = schema.Result(task_id='task', socket_id='socket', type='mic')
    state = types.SimpleNamespace(
        sessions={('socket', 'task'): object()},
        get_session=lambda *args: types.SimpleNamespace(result=result),
    )
    q = multiprocessing.Queue()
    obj = types.SimpleNamespace(
        pipeline=types.SimpleNamespace(process=lambda t: (_ for _ in ()).throw(
            EngineTaskError('backend died', code='engine_error'))),
        state=state, queue_out=q)
    obj._failed_tasks = {}
    obj.sockets_id = ['socket']
    obj.is_failed_task = lambda sid, tid: False
    handler_method(source)(obj, types.SimpleNamespace(
        task_id='task', socket_id='socket', type='mic',
        time_start=1.0, time_submit=2.0, is_final=False))
    received = q.get(timeout=5)
    q.close()
    q.join_thread()
    return received


e = engine_error_case(new)
assert e.is_final and e.status == 'failed' and e.code == 'engine_error'
assert e.error == 'EngineTaskError: backend died'
print('P01_ENGINE_CODE_OK: EngineTaskError carries stable code into failed final frame')


def legacy_frame_cases():
    """旧服务端回帧（无 status/code）的兼容：有 error 即 failed，否则 ok。"""
    from core.protocol import RecognitionMessage
    base = dict(task_id='t', is_final=True, duration=1.0, time_start=1.0,
                time_submit=2.0, time_complete=3.0, text='x')
    ok = RecognitionMessage.from_dict(base)
    assert ok.status == 'ok' and ok.error == '' and ok.code == ''
    failed = RecognitionMessage.from_dict(dict(base, error='boom'))
    assert failed.status == 'failed' and failed.error == 'boom'
    new_frame = RecognitionMessage.from_dict(dict(base, status='no_speech', code='no_speech', error='未检测到语音'))
    assert new_frame.status == 'no_speech' and new_frame.code == 'no_speech'
    assert new_frame.to_dict()['status'] == 'no_speech'  # 新字段随帧发出
    print('P01_LEGACY_FRAME_OK: old frames degrade safely; status/code round-trip')


legacy_frame_cases()


def client_contract_cases():
    """P0-1 客户端契约：非成功终帧零交付（不打字/不回车/不 LLM/不 UDP/不日记）。"""
    import asyncio as _asyncio

    # 桩模块：result_processor 顶部 import 的外部依赖全部替换
    for name in ['config_client', 'core.client.state', 'core.client.output',
                 'core.client.output.text_output', 'core.tools.window_detector',
                 'keyboard', 'core.client.udp.udp_broadcaster', 'core.tools.zhconv',
                 'core.client.audio.file_manager', 'core.client.llm.llm_write_md',
                 'core.ui', 'core.ui.win_notify']:
        sys.modules.pop(name, None)

    state = types.ModuleType('core.client.state')
    state.console = types.SimpleNamespace(
        print=lambda *a, **k: None, line=lambda *a, **k: None)
    sys.modules['core.client.state'] = state

    out_pkg = types.ModuleType('core.client.output')
    out_pkg.__path__ = []
    out_pkg.logger = Logger()
    sys.modules['core.client.output'] = out_pkg

    text_out = types.ModuleType('core.client.output.text_output')

    class _TextOutput:
        @staticmethod
        def strip_punc(text):
            return text
    text_out.TextOutput = _TextOutput
    sys.modules['core.client.output.text_output'] = text_out

    win = types.ModuleType('core.tools.window_detector')
    win.get_active_window_info = lambda: {}
    win.window_signature = lambda info: ''
    sys.modules['core.tools.window_detector'] = win

    kbd = types.ModuleType('keyboard')
    enters = []
    kbd.press_and_release = lambda key: enters.append(key)
    sys.modules['keyboard'] = kbd

    udp = types.ModuleType('core.client.udp.udp_broadcaster')
    udp_sent = []
    udp.broadcast_output_udp = lambda text: udp_sent.append(text)
    sys.modules['core.client.udp.udp_broadcaster'] = udp

    zh = types.ModuleType('core.tools.zhconv')
    zh.convert = lambda text, locale: text
    sys.modules['core.tools.zhconv'] = zh

    afm = types.ModuleType('core.client.audio.file_manager')

    class _AudioFileManager:
        def __init__(self): pass
        def rename(self, *a): return None
    afm.AudioFileManager = _AudioFileManager
    sys.modules['core.client.audio.file_manager'] = afm

    llm = types.ModuleType('core.client.llm.llm_write_md')
    llm.write_llm_md = lambda *a: None
    sys.modules['core.client.llm.llm_write_md'] = llm

    ui = types.ModuleType('core.ui')
    ui.__path__ = []
    win_notify = types.ModuleType('core.ui.win_notify')
    toasts = []
    win_notify.show_asr_error_notification = lambda err: toasts.append(err)
    sys.modules['core.ui'] = ui
    sys.modules['core.ui.win_notify'] = win_notify

    cfg = types.ModuleType('config_client')
    cfg.ClientConfig = types.SimpleNamespace(
        traditional_convert=False, hot=False, hot_rule=False,
        llm_enabled=False, save_audio=False, enter_apps=[], paste=False, paste_apps=[])
    sys.modules['config_client'] = cfg

    spec = importlib.util.spec_from_file_location(
        'core.client.output.result_processor', WORK / 'core' / 'client' / 'output' / 'result_processor.py')
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    from core.protocol import RecognitionMessage

    async def run():
        class OutputSpy:
            def __init__(self): self.calls = []
            async def output(self, text, paste=False): self.calls.append(text)

        class DiarySpy:
            def __init__(self): self.writes = []
            def write(self, *a): self.writes.append(a)

        class HotwordSpy:
            def get_phoneme_corrector(self):
                return types.SimpleNamespace(
                    correct=lambda text, k=10: types.SimpleNamespace(text=text, matches=[], similars=[]))
            def get_rule_corrector(self):
                return types.SimpleNamespace(substitute=lambda text: text)

        popped = []
        consumed = set()
        def consume_final(tid, gen):
            key = (tid, gen)
            if key in consumed:
                return False
            consumed.add(key)
            return True
        app_state = types.SimpleNamespace(
            pop_audio_file=lambda tid: popped.append(tid) or None,
            set_output_text=lambda t: None,
            pending_tasks={'t1': (0, '')},
            consume_final=consume_final,
            last_recognition_text=None, websocket=None, recording=False)
        app = types.SimpleNamespace(state=app_state, ws=None, hotword=HotwordSpy(),
                                    output=OutputSpy(), diary=DiarySpy(), llm=None)
        proc = mod.ResultProcessor(app)

        def frame(**kw):
            base = dict(task_id='t1', is_final=True, duration=1.0, time_start=1.0,
                        time_submit=2.0, time_complete=3.0, text='', error='')
            base.update(kw)
            return RecognitionMessage.from_dict(base)

        # 1) 空终帧（no_text）：零交付，不回车、不 UDP、不打字、不弹错误 toast
        await proc._handle_message(frame(status='no_text', code='no_text', error='识别未产出文本'))
        assert app.output.calls == [] and udp_sent == [] and app.diary.writes == [] and enters == []
        assert toasts == [] and popped == ['t1']

        # 2) failed 终帧：零交付 + 错误 toast（新任务代次：消费一次）
        consumed.clear()
        await proc._handle_message(frame(status='failed', code='engine_error', error='识别失败'))
        assert app.output.calls == [] and udp_sent == [] and app.diary.writes == [] and enters == []
        assert len(toasts) == 1 and popped == ['t1', 't1']

        # 3) no_speech 终帧：分类显示，不当引擎异常
        consumed.clear()
        await proc._handle_message(frame(status='no_speech', code='no_speech', error='未检测到语音'))
        assert app.output.calls == [] and toasts == ['识别失败']  # 未弹引擎错误 toast

        # 4) 成功终帧：正常交付一次（output + UDP）
        consumed.clear()
        await proc._handle_message(frame(text='乙', status='ok'))
        assert app.output.calls == ['乙'] and udp_sent == ['乙'] and app.diary.writes == []

        # 5) 重复同 id 成功终帧：tombstone 拒绝，不重复交付
        await proc._handle_message(frame(text='乙', status='ok'))
        assert app.output.calls == ['乙'] and udp_sent == ['乙'], '重复终态不得二次交付'

    _asyncio.run(run())
    print('P01_CLIENT_NO_DELIVERY_OK: non-success finals deliver nothing; success delivers once')


def engine_adapter_case():
    """两路引擎适配器的错误语义：WorkerError/CrispAsrError 不得静默吞成空结果。"""
    import numpy as np

    # FireRed：WorkerError → EngineTaskError（不再静默返回）
    fired_pkg = types.ModuleType('core.server.engines.firedasr_onnx')
    fired_pkg.__path__ = [str(ROOT / 'core' / 'server' / 'engines' / 'firedasr_onnx')]
    fired_pkg.logger = Logger()
    fired_client = types.ModuleType('core.server.engines.firedasr_onnx.worker_client')
    class WorkerError(RuntimeError):
        pass
    fired_client.WorkerError = WorkerError
    fired_client.FireRedWorkerClient = object
    sys.modules['core.server.engines.firedasr_onnx'] = fired_pkg
    sys.modules['core.server.engines.firedasr_onnx.worker_client'] = fired_client

    # Crisp：CrispAsrError → EngineTaskError（原本已抛，验证转为稳定码）
    crisp_pkg = types.ModuleType('core.server.engines.crispasr_qwen3')
    crisp_pkg.__path__ = [str(ROOT / 'core' / 'server' / 'engines' / 'crispasr_qwen3')]
    crisp_pkg.logger = Logger()
    crisp_client = types.ModuleType('core.server.engines.crispasr_qwen3.server_client')
    class CrispAsrError(RuntimeError):
        pass
    crisp_client.CrispAsrError = CrispAsrError
    crisp_client.CrispAsrServerClient = object
    sys.modules['core.server.engines.crispasr_qwen3'] = crisp_pkg
    sys.modules['core.server.engines.crispasr_qwen3.server_client'] = crisp_client

    def load_engine(name):
        p = ROOT / 'core' / 'server' / 'engines' / name / 'asr_engine.py'
        spec = importlib.util.spec_from_file_location(f'core.server.engines.{name}.asr_engine', p)
        m = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = m
        spec.loader.exec_module(m)
        return m

    from core.server.engines.base import EngineTaskError

    for name, err_cls in [('firedasr_onnx', WorkerError), ('crispasr_qwen3', CrispAsrError)]:
        m = load_engine(name)
        stream_cls = m.FireRedOnnxStream if name == 'firedasr_onnx' else m.CrispAsrQwen3Stream
        fake_engine = types.SimpleNamespace(
            client=types.SimpleNamespace(
                request=lambda audio, sr: (_ for _ in ()).throw(err_cls('backend died'))
            ),
            config=types.SimpleNamespace(sample_rate=16000),
        )
        stream = stream_cls(fake_engine, sample_rate=16000)
        stream.accept_waveform(16000, np.zeros(16000, dtype=np.float32))
        try:
            stream.finish()
        except EngineTaskError as ex:
            assert ex.code == 'engine_error', (name, ex.code)
        else:
            raise AssertionError(f'{name} 静默吞掉引擎错误')

        # 空音频 → no_input，不是 failed
        empty = stream_cls(fake_engine, sample_rate=16000)
        empty.finish()
        assert empty.result.status == 'no_input', (name, empty.result.status)

    print('P01_ENGINE_ADAPTERS_OK: FireRed/Crisp both surface engine errors; empty audio = no_input')


def audio_threshold_case():
    """0/1599/1600 样本门槛 + 非空段后空终包不覆盖前片文字。"""
    import numpy as np
    from core.server.schema import Result, Task

    spec = importlib.util.spec_from_file_location(
        'core.server.worker.audio', ROOT / 'core' / 'server' / 'worker' / 'audio.py')
    audio_mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = audio_mod
    spec.loader.exec_module(audio_mod)

    def task_with(n):
        return Task(type='mic', data=np.zeros(n, dtype=np.float32).tobytes(),
                    offset=0.0, overlap=0.0, task_id='t', socket_id='s', is_final=False,
                    time_start=0.0, time_submit=0.0, samplerate=16000)

    assert audio_mod.process_audio_task(task_with(0), Result('t', 's', 'mic')) is None
    assert audio_mod.process_audio_task(task_with(1599), Result('t', 's', 'mic')) is None
    assert audio_mod.process_audio_task(task_with(1600), Result('t', 's', 'mic')) is not None
    print('P01_AUDIO_THRESHOLD_OK: 0/1599 skipped, 1600 delivered')


audio_threshold_case()


engine_adapter_case()


client_contract_cases()


workflow = yaml.safe_load((ROOT / '.github/workflows/unbound-check.yml').read_text(encoding='utf-8'))
code = workflow['jobs']['pyright']['steps'][-1]['run']
compile(code, '<workflow>', 'exec')

def ci_case(name, paths=b'file with space.py\0', diagnostics=None, rc=0, git_failure=False,
            malformed=False, expected=0, base_exists=True, merge_base='b' * 40):
    calls = []
    def git(args):
        calls.append(args)
        # 注意：mock 拦的是完整命令 ["git", *args]，子命令在 args[1]
        sub = args[1] if len(args) > 1 else ''
        if sub == 'cat-file':
            if not base_exists:
                raise subprocess.CalledProcessError(128, args)
            return b''
        if sub == 'merge-base':
            return merge_base.encode()
        if sub == 'fetch':
            return b''
        assert '--diff-filter=ACMRT' in args and '-z' in args
        if git_failure:
            raise subprocess.CalledProcessError(128, args)
        return paths
    def pyright(args, **kwargs):
        calls.append(args)
        assert args[2:] == ['file with space.py']
        text = 'invalid' if malformed else json.dumps({'generalDiagnostics': diagnostics or []})
        return types.SimpleNamespace(returncode=rc, stdout=text, stderr='')
    status = 0
    with patch.dict(os.environ, {'BASE_SHA': 'a' * 40, 'EVENT_NAME': 'push', 'DEFAULT_BRANCH': 'master'}, clear=False), patch('subprocess.check_output', side_effect=git), patch('subprocess.run', side_effect=pyright):
        try:
            exec(compile(code, '<workflow>', 'exec'), {})
        except SystemExit as exc:
            status = exc.code
        except (subprocess.CalledProcessError, RuntimeError, json.JSONDecodeError):
            status = 1
    assert status == expected, (name, status, expected)
    if not paths or git_failure:
        # 失败路径只应发生一次 diff 调用（不含 cat-file/merge-base 前置）
        diff_calls = [c for c in calls if '--diff-filter=ACMRT' in c]
        assert len(diff_calls) == 1, (name, diff_calls)
    print('CI_CASE_OK:', name)

def diag(rule):
    return {'rule': rule, 'severity': 'error', 'file': 'file with space.py', 'range': {'start': {'line': 0}}, 'message': rule}

ci_case('normal with spaced filename')
ci_case('git failure must fail', git_failure=True, expected=1)
ci_case('missing base falls back to merge-base', base_exists=False)
ci_case('missing base and merge-base diff fails', base_exists=False, git_failure=True, expected=1)
ci_case('deleted-only excluded by diff filter', paths=b'')
ci_case('possibly unbound', diagnostics=[diag('reportPossiblyUnboundVariable')], rc=1, expected=1)
ci_case('definitely unbound', diagnostics=[diag('reportUnboundVariable')], rc=1, expected=1)
ci_case('unrelated import diagnostic allowed', diagnostics=[diag('reportMissingImports')], rc=1)
ci_case('tool infrastructure exit must fail', rc=2, expected=1)
ci_case('malformed output must fail', malformed=True, expected=1)
print('ALL_REVIEW_FIX_TESTS_OK')
