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


def main() -> int:
    check('P1-2 设备索引传递', p1_2_device_index)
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
