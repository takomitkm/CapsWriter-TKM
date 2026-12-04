# coding: utf-8
"""macOS 适配的 CI 冒烟（在 macos-latest runner 上跑）。

这个脚本**不**验证真实的按键输入——那需要「辅助功能」(Accessibility) 权限，
GitHub runner 无法非交互授予，pynput 会静默收不到任何事件。它验证的是
无 GUI 权限下能确定的三件事：

1. `key_mapper_macos.py` 在真实 macOS + 真实 pynput 下能加载，
   映射表与 pynput 的实际 Key 命名逐项一致；
2. darwin 下 `ClientConfig.shortcuts` 的默认值是右 Command + suppress=False；
3. 相关文件能被 AST 解析（抓语法错误），且不引用 Windows 专有符号。

隔离加载的原因：`core.client.__init__` 会 import 整个客户端（含 tkhtmlview /
sounddevice / Windows-only 依赖），在 macOS CI 上装不齐也不该为冒烟装全套。
所以这里用合成包把 `key_mapper_macos.py` 单独加载，测的是真实文件本身。

非 darwin 平台只跑平台无关部分，macOS 专有断言打印 SKIP。
"""

from __future__ import annotations

import ast
import importlib.util
import sys
import traceback
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHORTCUT_DIR = ROOT / 'core' / 'client' / 'shortcut'
sys.path.insert(0, str(ROOT))
IS_MACOS = sys.platform == 'darwin'
FAILED = 0


def check(name: str, fn) -> None:
    global FAILED
    try:
        fn()
        print(f'OK   {name}')
    except Exception:
        FAILED += 1
        print(f'FAIL {name}')
        traceback.print_exc()


def skip(name: str, why: str) -> None:
    print(f'SKIP {name} ({why})')


# ---------------------------------------------------------------- 平台无关

def config_imports() -> None:
    import config_client
    assert config_client.ClientConfig.port == '6016'
    assert config_client.ClientConfig.threshold > 0


def files_parse() -> None:
    """macOS 适配涉及的 5 个文件都能被 AST 解析。"""
    targets = [
        ROOT / 'config_client.py',
        SHORTCUT_DIR / 'key_mapper.py',
        SHORTCUT_DIR / 'key_mapper_macos.py',
        SHORTCUT_DIR / 'shortcut_manager.py',
        ROOT / 'core' / 'client' / 'llm' / 'llm_get_selection.py',
    ]
    for p in targets:
        assert p.is_file(), f'缺文件: {p}'
        ast.parse(p.read_text(encoding='utf-8'), filename=str(p))


def no_windows_only_symbols_in_macos_module() -> None:
    """macOS 模块不得在代码里引用 Windows 专有符号（注释/文档串里提到不算）。"""
    tree = ast.parse((SHORTCUT_DIR / 'key_mapper_macos.py').read_text(encoding='utf-8'))
    used = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            used.add(node.id)
        elif isinstance(node, ast.Attribute):
            used.add(node.attr)
    banned = {'win32_event_filter', 'KeyTranslator', 'win32api', 'pywin32'}
    hit = sorted(used & banned)
    assert not hit, f'key_mapper_macos.py 代码里引用了 Windows 专有符号: {hit}'


def load_macos_module():
    """用合成包加载真实的 key_mapper_macos.py（绕开 core.client.__init__）。"""
    pkg = types.ModuleType('_macos_probe')
    pkg.__path__ = [str(SHORTCUT_DIR)]
    pkg.logger = __import__('logging').getLogger('macos-probe')
    sys.modules['_macos_probe'] = pkg
    spec = importlib.util.spec_from_file_location(
        '_macos_probe.key_mapper_macos',
        str(SHORTCUT_DIR / 'key_mapper_macos.py'),
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def macos_module_loads() -> None:
    mod = load_macos_module()
    assert callable(mod.pynput_key_to_name)
    assert callable(mod.pynput_mouse_to_name)
    assert callable(mod.check_permissions)


# ---------------------------------------------------------------- macOS 专有

def macos_platform_flag() -> None:
    """config_client 在 darwin 上必须把 IS_MACOS 算成 True。"""
    import config_client
    assert config_client.IS_MACOS is True, 'darwin 上 config_client.IS_MACOS 必须为 True'


def macos_pynput_key_enum() -> None:
    """真实 pynput Key 枚举在 macOS 上必须有这些成员。"""
    from pynput import keyboard
    needed = ('cmd', 'cmd_l', 'cmd_r', 'alt', 'alt_l', 'alt_r',
              'ctrl', 'ctrl_l', 'ctrl_r', 'shift', 'shift_l', 'shift_r')
    missing = [n for n in needed if not hasattr(keyboard.Key, n)]
    assert not missing, f'pynput.Key 缺成员: {missing}'


def macos_key_name_mapping() -> None:
    from pynput import keyboard
    mod = load_macos_module()
    for member in ('cmd', 'cmd_l', 'cmd_r', 'caps_lock', 'f1', 'shift_l'):
        key = getattr(keyboard.Key, member)
        got = mod.pynput_key_to_name(key)
        assert got == key.name, f'{member}: 期望 {key.name!r}，实得 {got!r}'
    assert mod.pynput_key_to_name(keyboard.KeyCode.from_char('a')) == 'a'


def macos_default_config() -> None:
    from config_client import ClientConfig
    sc = ClientConfig.shortcuts
    assert len(sc) == 1, f'macOS 默认应只有 1 个快捷键，实得 {len(sc)}: {sc}'
    only = sc[0]
    assert only['key'] == 'cmd_r', f"默认键应为 cmd_r，实得 {only['key']}"
    assert only['type'] == 'keyboard'
    assert only['suppress'] is False, 'macOS 不支持 suppress，默认必须 False'
    assert only['hold_mode'] is True
    assert only['enabled'] is True


def macos_manager_wires_macos_paths() -> None:
    """静态确认 ShortcutManager 真的接到 macOS 实现（不 import，避免拖全客户端）。"""
    src = (SHORTCUT_DIR / 'shortcut_manager.py').read_text(encoding='utf-8')
    assert 'key_mapper_macos' in src, 'shortcut_manager 未引用 key_mapper_macos'
    assert '_on_press_macos' in src and '_on_release_macos' in src, \
        '缺少 macOS 按键回调'
    assert 'macos_check_permissions' in src, '缺少 macOS 辅助功能权限检查'
    assert 'if IS_MACOS:' in src, '缺少 IS_MACOS 分支'


def main() -> int:
    check('config_client imports', config_imports)
    check('macOS adapter files parse', files_parse)
    check('no Windows-only symbols in macOS module', no_windows_only_symbols_in_macos_module)
    check('key_mapper_macos loads in isolation', macos_module_loads)

    if IS_MACOS:
        check('config_client.IS_MACOS is True', macos_platform_flag)
        check('pynput Key enum has macOS members', macos_pynput_key_enum)
        check('key name mapping matches pynput', macos_key_name_mapping)
        check('macOS default config', macos_default_config)
        check('ShortcutManager wires macOS paths', macos_manager_wires_macos_paths)
    else:
        for name in ('config_client.IS_MACOS is True', 'pynput Key enum has macOS members',
                     'key name mapping matches pynput', 'macOS default config',
                     'ShortcutManager wires macOS paths'):
            skip(name, f'not darwin ({sys.platform})')

    print()
    if FAILED:
        print(f'MACOS_SMOKE_FAILED ({FAILED})')
        return 1
    print('MACOS_SMOKE_OK')
    return 0


if __name__ == '__main__':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except (AttributeError, ValueError):
        pass
    raise SystemExit(main())
