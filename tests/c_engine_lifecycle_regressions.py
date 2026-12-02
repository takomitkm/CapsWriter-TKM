# coding: utf-8
"""C 批定向回归：模型校验与生效配置一致性、子进程/HTTP 收尾。

先建立失败夹具，再驱动实现。
"""
import ast
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class Logger:
    def __getattr__(self, name):
        return lambda *a, **k: None


def load_check_model(config_obj, model_paths, input_stub, console_stub):
    """以可注入的 Config/ModelPaths 加载 check_model 并返回其函数。"""
    src = ROOT / 'core/server/worker/check_model.py'
    tree = ast.parse(src.read_text(encoding='utf-8'))
    fns = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    ns = {
        'sys': types.SimpleNamespace(exit=lambda code=0: (_ for _ in ()).throw(SystemExit(code))),
        'Path': Path,
        'Config': config_obj,
        'ModelPaths': model_paths,
        'ModelDownloadLinks': types.SimpleNamespace(models_page='http://x'),
        'console': console_stub,
        'logger': Logger(),
        'input': input_stub,
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=fns, type_ignores=[])),
                 '<check_model>', 'exec'), ns)
    return ns['check_model']


def effective_config_case():
    """P1-4: check_model 必须按实际生效的引擎配置检查，而不是固定 ModelPaths。

    FireRed 的 use_vad=false 时不应要求 VAD 文件；生效路径来自 Args 覆盖。
    """
    import tempfile
    import config_server
    tmp = Path(tempfile.mkdtemp())
    # 生效配置：自定义路径，只放 use_vad=false 时需要的文件
    py = tmp / 'python.exe'; py.write_bytes(b'x')
    punc = tmp / 'punc'; punc.mkdir()
    (tmp / 'encoder.f32.onnx').write_bytes(b'x')
    (tmp / 'decoder.int8.onnx').write_bytes(b'x')
    (tmp / 'tokens.txt').write_text('a 0\n', encoding='utf-8')

    A = config_server.FireRedOnnxArgs
    saved = {k: getattr(A, k) for k in ('model_dir', 'punc_dir', 'vad_dir', 'python_exe', 'use_vad', 'graph')}
    A.model_dir = str(tmp)
    A.punc_dir = str(punc)
    A.vad_dir = ''
    A.python_exe = str(py)
    A.use_vad = False
    A.graph = 'mixed'

    config = types.SimpleNamespace(model_type='firedasr_onnx')
    paths = types.SimpleNamespace(model_dir=tmp)
    console = types.SimpleNamespace(print=lambda *a, **k: None)
    exits = []
    def input_stub(*a):
        raise AssertionError('生效配置齐全时不应等待 input')
    check = load_check_model(config, paths, input_stub, console)
    try:
        check()
    except SystemExit as e:
        exits.append(e.code)
    finally:
        for k, v in saved.items():
            setattr(A, k, v)
    assert exits == [], f'生效配置齐全却退出了: {exits}'
    print('C_EFFECTIVE_CONFIG_OK: check_model uses effective config, not fixed paths')


def mimo_no_key_case():
    """P1-4: mimo_api 无 key 必须明确报错，不能因未定义 required_files 崩 NameError。"""
    config = types.SimpleNamespace(model_type='mimo_api')
    paths = types.SimpleNamespace(model_dir=Path('.'))
    printed = []
    console = types.SimpleNamespace(print=lambda *a, **k: printed.append(' '.join(str(x) for x in a)))
    def input_stub(*a):
        return ''
    check = load_check_model(config, paths, input_stub, console)
    # 注入 mimo 无 key
    import config_server
    code = None
    try:
        check()
    except SystemExit as e:
        code = e.code
    except NameError as e:
        raise AssertionError(f'mimo_api 无 key 触发 NameError（未定义变量）: {e}')
    assert code == 1, f'mimo_api 无 key 应 exit 1，实际 {code}'
    print('C_MIMO_NO_KEY_OK: mimo_api missing key exits cleanly without NameError')


def effective_config_missing_case():
    """负向：缺 tokens.txt 时 check_model 必须拒绝（防止测试假绿）。"""
    import tempfile
    import config_server
    tmp = Path(tempfile.mkdtemp())
    py = tmp / 'python.exe'; py.write_bytes(b'x')
    punc = tmp / 'punc'; punc.mkdir()
    (tmp / 'encoder.f32.onnx').write_bytes(b'x')
    (tmp / 'decoder.int8.onnx').write_bytes(b'x')
    # 故意不放 tokens.txt

    A = config_server.FireRedOnnxArgs
    saved = {k: getattr(A, k) for k in ('model_dir', 'punc_dir', 'vad_dir', 'python_exe', 'use_vad', 'graph')}
    A.model_dir = str(tmp); A.punc_dir = str(punc); A.vad_dir = ''
    A.python_exe = str(py); A.use_vad = False; A.graph = 'mixed'
    config = types.SimpleNamespace(model_type='firedasr_onnx')
    paths = types.SimpleNamespace(model_dir=tmp)
    console = types.SimpleNamespace(print=lambda *a, **k: None)
    def input_stub(*a):
        return ''
    check = load_check_model(config, paths, input_stub, console)
    code = None
    try:
        check()
    except SystemExit as e:
        code = e.code
    finally:
        for k, v in saved.items():
            setattr(A, k, v)
    assert code == 1, f'缺 tokens.txt 应 exit 1，实际 {code}'
    print('C_EFFECTIVE_CONFIG_MISSING_OK: missing tokens.txt rejected')


def pump_generation_case():
    """P1-3: 旧代次 reader 在 close/restart 后不得给新队列投 EOF。"""
    src = ROOT / 'core/server/engines/firedasr_onnx/worker_client.py'
    tree = ast.parse(src.read_text(encoding='utf-8'))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'FireRedWorkerClient')
    pump = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == '_pump')
    ns = {'logger': Logger()}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[pump], type_ignores=[])),
                 '<pump>', 'exec'), ns)
    fn = ns['_pump']

    import queue
    import threading
    old_q = queue.Queue()
    new_q = queue.Queue()
    release = threading.Event()

    class BlockingStdout:
        def __iter__(self):
            yield '{"text": "old"}\n'
            release.wait(5)   # 模拟 close/restart 发生在读取过程中
            return
    old_proc = types.SimpleNamespace(stdout=BlockingStdout())

    obj = types.SimpleNamespace(_proc=old_proc, _q=old_q)
    t = threading.Thread(target=fn, args=(obj,), daemon=True)
    t.start()
    # 旧线程读到第一行后阻塞；此时 close 把 _q 置 None，restart 换成 new_q
    obj._q = new_q
    release.set()
    t.join(5)
    assert new_q.empty(), f'旧代次污染了新队列: {list(new_q.queue)}'
    print('C_PUMP_GENERATION_OK: stale reader EOF stays on its own queue')


if __name__ == '__main__':
    effective_config_case()
    effective_config_missing_case()
    mimo_no_key_case()
    pump_generation_case()
    print('ALL_C_TESTS_OK')
