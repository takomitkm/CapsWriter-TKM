# coding: utf-8
"""P0-4 Windows 真机验收（不进 CI，本机/校机手动跑）。

用真实 Win32 窗口与真实剪贴板验证计划要求的两件事：

1. 两个编辑窗口：录音时在 A，识别结果回来前切到 B，结果不得上屏到 B
   （也不得自动回车 / 调 LLM / 发 UDP / 写日记）。
2. 粘贴输出时用户在这 0.1s 内复制了新内容，剪贴板不得被旧内容覆盖。

窗口是真实 Tk 顶层窗口（有真实 HWND），window_detector / 剪贴板读写 /
_auto_enter / _handle_message 都是真实实现（只把与窗口无关的副作用做成
spy，便于断言"没有发生"）。
"""
import ast
import asyncio
import ctypes
import importlib.util
import sys
import time
import types
from ctypes import wintypes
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


# ---------------------------------------------------------------- Win32
user32 = ctypes.WinDLL('user32', use_last_error=True)
kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = wintypes.HANDLE
kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]

CF_UNICODETEXT = 13
GA_ROOT = 2


def _open_clipboard(timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if user32.OpenClipboard(None):
            return
        if time.monotonic() > deadline:
            raise OSError(f'OpenClipboard 失败 err={ctypes.get_last_error()}')
        time.sleep(0.02)


def clipboard_get() -> str:
    _open_clipboard()
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ''
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return ''
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def clipboard_set(text: str) -> None:
    data = (text + '\0').encode('utf-16-le')
    assert user32.OpenClipboard(None)
    try:
        user32.EmptyClipboard()
        handle = kernel32.GlobalAlloc(0x0042, len(data))  # GMEM_MOVEABLE|GMEM_ZEROINIT
        assert handle
        ptr = kernel32.GlobalLock(handle)
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(handle)
        assert user32.SetClipboardData(CF_UNICODETEXT, handle)
    finally:
        user32.CloseClipboard()


def hwnd_of(tk_window) -> int:
    hwnd = tk_window.winfo_id()
    root = user32.GetAncestor(hwnd, GA_ROOT)
    return int(root or hwnd)


user32.GetForegroundWindow.restype = wintypes.HWND


def force_foreground(hwnd: int) -> None:
    user32.ShowWindow(hwnd, 9)          # SW_RESTORE
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.05)
    if int(user32.GetForegroundWindow() or 0) == hwnd:
        time.sleep(0.2)
        return
    # 前台锁：先按一下 Alt 解除限制，再抢一次（经典 SetForegroundWindow 绕法）
    VK_MENU, KEYEVENTF_KEYUP = 0x12, 0x0002
    user32.keybd_event(VK_MENU, 0, 0, 0)
    user32.SetForegroundWindow(hwnd)
    user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
    time.sleep(0.25)
    assert int(user32.GetForegroundWindow() or 0) == hwnd, \
        f'SetForegroundWindow 失败: want={hwnd} got={int(user32.GetForegroundWindow() or 0)}'


# ---------------------------------------------------------------- 真实窗口
class TwoWindows:
    def __init__(self):
        import tkinter as tk
        self.tk = tk
        self.root = tk.Tk()
        self.root.title('p04-A')
        self.root.geometry('320x200+60+60')
        self.text_a = tk.Text(self.root, height=8)
        self.text_a.pack(fill='both', expand=True)
        self.win_b = tk.Toplevel(self.root)
        self.win_b.title('p04-B')
        self.win_b.geometry('320x200+420+60')
        self.text_b = tk.Text(self.win_b, height=8)
        self.text_b.pack(fill='both', expand=True)
        self.root.update()
        self.win_b.update()
        self.hwnd_a = hwnd_of(self.root)
        self.hwnd_b = hwnd_of(self.win_b)

    def destroy(self):
        try:
            self.root.destroy()
        except Exception:
            pass


# ---------------------------------------------------------------- P0-4 用例
def p0_4_cross_window() -> None:
    """录音在 A、结果前切到 B：真实窗口签名不同，输出必须为 0。"""
    from core.tools.window_detector import get_active_window_info, window_signature

    w = TwoWindows()
    try:
        force_foreground(w.hwnd_a)
        sig_a = window_signature(get_active_window_info())
        assert sig_a, '窗口 A 没取到签名'
        force_foreground(w.hwnd_b)
        sig_b = window_signature(get_active_window_info())
        assert sig_b, '窗口 B 没取到签名'
        assert sig_a != sig_b, f'A/B 签名相同: {sig_a!r}'
        print(f'     A={sig_a!r} B={sig_b!r}')

        # 真实 _handle_message：pending 里存 A 的签名，但当前前台是 B
        calls = run_handle_message(win_a=(w.hwnd_a, 'p04-A'), target_sig=sig_a)
        assert calls['output'] == [], f"不应上屏，实际 {calls['output']}"
        assert calls['udp'] == [] and calls['diary'] == [], calls
        assert calls['enter'] == [], calls
        print('     cross-window: output/udp/diary/enter 全部为 0')
    finally:
        w.destroy()


def p0_4_auto_enter_guard() -> None:
    """_auto_enter 在焦点切走后不得把回车打进 B 窗口。"""
    w = TwoWindows()
    try:
        force_foreground(w.hwnd_a)
        from core.tools.window_detector import get_active_window_info, window_signature
        sig_a = window_signature(get_active_window_info())

        # 焦点切到 B，然后跑真实 _auto_enter（target=A）
        force_foreground(w.hwnd_b)
        auto_enter = load_auto_enter()
        asyncio.run(auto_enter(0.2, sig_a))
        w.root.update()
        w.win_b.update()
        assert w.text_b.get('1.0', 'end-1c') == '', '回车落进了 B 窗口'
        print('     B 窗口文本为空（回车被取消）')

        # 对照：焦点仍在 A 时，回车应真的打进 A
        force_foreground(w.hwnd_a)
        w.text_a.focus_force()
        w.root.update()
        asyncio.run(auto_enter(0.2, sig_a))
        time.sleep(0.3)
        w.root.update()
        assert '\n' in w.text_a.get('1.0', 'end-1c') or w.text_a.index('end-1c') != '1.0', \
            '对照场景回车未进入 A'
        print('     A 窗口收到了回车（对照通过）')
    finally:
        w.destroy()


def p0_4_clipboard() -> None:
    """真实剪贴板：粘贴后用户立刻复制新内容，不得被旧值回写覆盖。"""
    import importlib.util as iu  # noqa: F401

    # 真实 pyclip 不可用，替换成真实 Win32 剪贴板实现（读写都是系统剪贴板）
    fake_pyclip = types.SimpleNamespace(
        paste=lambda: clipboard_get().encode('utf-8'),
        copy=lambda text: clipboard_set(text if isinstance(text, str) else str(text)),
    )
    source = ROOT / 'core' / 'client' / 'output' / 'text_output.py'
    tree = ast.parse(source.read_text(encoding='utf-8'))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'TextOutput')
    fn = next(n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == '_paste_text')

    ns = {
        'asyncio': asyncio,
        'pyclip': fake_pyclip,
        'pynput_keyboard': types.SimpleNamespace(
            Controller=lambda: types.SimpleNamespace(
                pressed=lambda *a, **k: _NullCtx(), tap=lambda *a, **k: None),
            Key=types.SimpleNamespace(ctrl='ctrl', cmd='cmd')),
        'platform': types.SimpleNamespace(system=lambda: 'Windows'),
        'Config': types.SimpleNamespace(restore_clip=True),
        'logger': types.SimpleNamespace(debug=lambda *a, **k: None),
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[])),
                 str(source), 'exec'), ns)

    class Obj:
        _paste_text = ns['_paste_text']

    obj = Obj()

    # 场景 1：用户没动 → 还原旧内容
    clipboard_set('user-old')
    asyncio.run(obj._paste_text('识别结果'))
    assert clipboard_get() == 'user-old', f'应还原旧剪贴板，实得 {clipboard_get()!r}'
    print('     剪贴板还原正常')

    # 场景 2：复制后用户立刻复制了新内容 → 不能覆盖
    clipboard_set('user-old')
    real_copy = fake_pyclip.copy

    def copy_then_user(text):
        real_copy(text)
        clipboard_set('user-new')   # 模拟用户在这 0.1 s 内复制

    fake_pyclip.copy = copy_then_user
    asyncio.run(obj._paste_text('识别结果'))
    assert clipboard_get() == 'user-new', f'用户新内容被覆盖: {clipboard_get()!r}'
    print('     用户新内容保留（未被回写覆盖）')
    fake_pyclip.copy = real_copy


class _NullCtx:
    def __enter__(self):
        return None

    def __exit__(self, *a):
        return False


# ---------------------------------------------------------------- 真实 _handle_message
def load_auto_enter():
    source = ROOT / 'core' / 'client' / 'output' / 'result_processor.py'
    tree = ast.parse(source.read_text(encoding='utf-8'))
    fn = next(n for n in tree.body
              if isinstance(n, ast.AsyncFunctionDef) and n.name == '_auto_enter')
    ns = {
        'asyncio': asyncio,
        'keyboard': types.SimpleNamespace(press_and_release=lambda key: _send_enter_pynput()),
        'logger': types.SimpleNamespace(warning=lambda *a, **k: None,
                                        debug=lambda *a, **k: None),
        'window_signature': __import__('core.tools.window_detector',
                                       fromlist=['window_signature']).window_signature,
        'get_active_window_info': __import__('core.tools.window_detector',
                                             fromlist=['get_active_window_info']).get_active_window_info,
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[])),
                 str(source), 'exec'), ns)
    return ns['_auto_enter']


def _send_enter_pynput() -> None:
    """真实发送一个 Enter 键（pynput Controller），不是桩。"""
    from pynput.keyboard import Controller, Key
    ctrl = Controller()
    ctrl.press(Key.enter)
    time.sleep(0.02)
    ctrl.release(Key.enter)


def _send_enter_real() -> None:
    """备用：SendInput 方式。"""
    KEYEVENTF_KEYUP = 0x0002
    VK_RETURN = 0x0D

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [('wVk', wintypes.WORD), ('wScan', wintypes.WORD),
                    ('dwFlags', wintypes.DWORD), ('time', wintypes.DWORD),
                    ('dwExtraInfo', ctypes.POINTER(ctypes.c_ulong))]

    class INPUT(ctypes.Structure):
        class _I(ctypes.Union):
            _fields_ = [('ki', KEYBDINPUT)]

        _anonymous_ = ('i',)
        _fields_ = [('type', wintypes.DWORD), ('i', _I)]

    def send(flags):
        inp = INPUT(type=1)  # INPUT_KEYBOARD
        inp.ki.wVk = VK_RETURN
        inp.ki.dwFlags = flags
        user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))

    send(0)
    time.sleep(0.02)
    send(KEYEVENTF_KEYUP)


def run_handle_message(win_a, target_sig: str) -> dict:
    """真实 _handle_message，配合最小 spy；当前前台保持 B。"""
    # 真实 window_detector 已在 sys.modules
    from core.tools.window_detector import get_active_window_info, window_signature  # noqa: F401
    # 桩掉与窗口无关的依赖，避免 import 整个客户端
    for name in ['config_client', 'core.client.state', 'core.client.output',
                 'core.client.output.text_output', 'keyboard',
                 'core.client.udp.udp_broadcaster', 'core.tools.zhconv',
                 'core.client.audio.file_manager', 'core.client.llm.llm_write_md',
                 'core.ui', 'core.ui.win_notify']:
        sys.modules.pop(name, None)

    state = types.ModuleType('core.client.state')
    state.console = types.SimpleNamespace(print=lambda *a, **k: None)
    sys.modules['core.client.state'] = state

    text_out = types.ModuleType('core.client.output.text_output')
    text_out.TextOutput = types.SimpleNamespace(
        strip_punc=lambda t: t,
        output=None)
    sys.modules['core.client.output.text_output'] = text_out

    kbd = types.ModuleType('keyboard')
    enters = []
    kbd.press_and_release = lambda key: enters.append(key)
    kbd._pressed_events = {}
    sys.modules['keyboard'] = kbd

    udp = types.ModuleType('core.client.udp.udp_broadcaster')
    udp_sent = []
    udp.broadcast_output_udp = lambda t: udp_sent.append(t)
    sys.modules['core.client.udp.udp_broadcaster'] = udp

    zh = types.ModuleType('core.tools.zhconv')
    zh.convert = lambda t, loc: t
    sys.modules['core.tools.zhconv'] = zh

    fm = types.ModuleType('core.client.audio.file_manager')
    fm.AudioFileManager = type('AudioFileManager', (), {})
    sys.modules['core.client.audio.file_manager'] = fm

    md = types.ModuleType('core.client.llm.llm_write_md')
    md.write_llm_md = lambda *a, **k: None
    md.write_md = lambda *a, **k: None
    sys.modules['core.client.llm.llm_write_md'] = md

    ui = types.ModuleType('core.ui')
    ui.__path__ = []
    sys.modules['core.ui'] = ui
    wn = types.ModuleType('core.ui.win_notify')
    wn.show_asr_error_notification = lambda *a, **k: None
    sys.modules['core.ui.win_notify'] = wn

    cfgs = types.ModuleType('config_client')
    cfgs.ClientConfig = types.SimpleNamespace(
        paste=False, paste_apps=[], enter_apps=[], llm_enabled=False,
        save_audio=False, traditional_convert=False, hot=False, hot_thresh=1)
    sys.modules['config_client'] = cfgs

    # 预建轻量包，阻断 core.client.__init__ 拉整个客户端（markdown/tkhtmlview 等）
    for pkg_name in ('core.client', 'core.client.output'):
        pkg_mod = types.ModuleType(pkg_name)
        pkg_mod.__path__ = []
        sys.modules[pkg_name] = pkg_mod
    log_stub = types.SimpleNamespace(
        info=lambda *a, **k: None, warning=lambda *a, **k: None,
        error=lambda *a, **k: None, debug=lambda *a, **k: None)
    sys.modules['core.client'].logger = log_stub
    sys.modules['core.client.output'].logger = log_stub

    # 真实 result_processor
    spec = importlib.util.spec_from_file_location(
        'core.client.output.result_processor',
        str(ROOT / 'core' / 'client' / 'output' / 'result_processor.py'))
    rp = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = rp
    spec.loader.exec_module(rp)

    from core.protocol import RecognitionMessage

    class OutputSpy:
        def __init__(self):
            self.calls = []

        async def output(self, text, paste=False):
            self.calls.append(text)

    class DiarySpy:
        def __init__(self):
            self.writes = []

        def write(self, *a):
            self.writes.append(a)

    class HotwordSpy:
        def get_phoneme_corrector(self):
            return types.SimpleNamespace(
                correct=lambda text, k=10: types.SimpleNamespace(
                    text=text, matches=[], similars=[]))

        def get_rule_corrector(self):
            return types.SimpleNamespace(substitute=lambda text: text)

    consumed = set()

    def consume_final(tid, gen):
        key = (tid, gen)
        if key in consumed:
            return False
        consumed.add(key)
        return True

    app_state = types.SimpleNamespace(
        pop_audio_file=lambda tid: None,
        set_output_text=lambda t: None,
        pending_tasks={'t1': (0, target_sig)},
        consume_final=consume_final,
        last_recognition_text=None, websocket=None, recording=False)
    out, diary = OutputSpy(), DiarySpy()
    app = types.SimpleNamespace(state=app_state, ws=None, hotword=HotwordSpy(),
                                output=out, diary=diary, llm=None)
    msg = RecognitionMessage.from_dict(dict(
        task_id='t1', is_final=True, duration=1.0, time_start=1.0,
        time_submit=2.0, time_complete=3.0, text='甲', status='ok', error=''))

    async def _run():
        proc = rp.ResultProcessor(app)   # 真实实现要求在运行中的事件循环里构造
        await proc._handle_message(msg)

    asyncio.run(_run())
    return {'output': out.calls, 'udp': udp_sent, 'diary': diary.writes, 'enter': enters}


def main() -> int:
    check('P0-4 两窗口交叉焦点', p0_4_cross_window)
    check('P0-4 自动回车跨窗防护', p0_4_auto_enter_guard)
    check('P0-4 真实剪贴板不被覆盖', p0_4_clipboard)
    print()
    if FAILED:
        print(f'P04_FIELD_FAILED ({FAILED})')
        return 1
    print('P04_FIELD_OK')
    return 0


if __name__ == '__main__':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except (AttributeError, ValueError):
        pass
    raise SystemExit(main())
