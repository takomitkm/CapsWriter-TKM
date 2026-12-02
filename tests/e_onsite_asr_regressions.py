# coding: utf-8
"""E 批定向回归：端侧离线识别（sherpa-onnx + SenseVoice int8）。

不依赖 Android 构建，覆盖两件事：
1. 模型清单工具（android/tools/model_manifest.py）的生成/校验/路径安全契约；
2. 仓库静态约束：AAR 版本与 SHA256 锁定、offline flavor 无 INTERNET、模型权重不入库。
"""
import importlib.util
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODEL_TOOL = ROOT / 'android' / 'tools' / 'model_manifest.py'


def load_model_tool():
    spec = importlib.util.spec_from_file_location('model_manifest_tool', MODEL_TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_model_dir(base: Path) -> Path:
    model_dir = base / 'sensevoice-int8'
    model_dir.mkdir()
    (model_dir / 'model.int8.onnx').write_bytes(b'fake-model-bytes')
    (model_dir / 'tokens.txt').write_bytes(b'tokens\n')
    return model_dir


def manifest_generation_case() -> None:
    tool = load_model_tool()
    with tempfile.TemporaryDirectory() as tmp:
        model_dir = _write_model_dir(Path(tmp))
        manifest = tool.build_manifest(model_dir)
        assert manifest['format'] == 'capswriter-model-manifest-v1'
        assert manifest['modelId'] == 'sensevoice-int8'
        assert manifest['modelVersion'] == '2024-07-17'
        names = [item['name'] for item in manifest['files']]
        assert names == ['model.int8.onnx', 'tokens.txt'], names
        model = manifest['files'][0]
        assert model['size'] == len(b'fake-model-bytes')
        assert model['sha256'] == tool.sha256_of_file(model_dir / 'model.int8.onnx')

        out = model_dir / 'model-manifest.json'
        tool.write_manifest(manifest, out)
        assert out.read_bytes().endswith(b'\n')
        parsed = tool.read_manifest(out)
        tool.verify_model_dir(model_dir, parsed)
    print('E_MANIFEST_GENERATION_OK')


def manifest_tamper_case() -> None:
    tool = load_model_tool()
    with tempfile.TemporaryDirectory() as tmp:
        model_dir = _write_model_dir(Path(tmp))
        manifest = tool.build_manifest(model_dir)
        (model_dir / 'model.int8.onnx').write_bytes(b'fake-model-bytes-TAMPERED')
        try:
            tool.verify_model_dir(model_dir, manifest)
        except ValueError as exc:
            assert '大小不符' in str(exc) or 'SHA256' in str(exc), exc
        else:
            raise AssertionError('篡改后的模型必须被拒绝')
    print('E_MANIFEST_TAMPER_REJECTED_OK')


def path_safety_case() -> None:
    tool = load_model_tool()
    bad_names = [
        '../model.int8.onnx', '/abs.onnx', 'sub/model.onnx', 'sub\\model.onnx',
        '..', '.hidden', 'C:\\evil.onnx', 'model.int8.onnx.', 'model.int8.onnx ',
        'CON', 'com1', '', 'a\x00b',
    ]
    for name in bad_names:
        assert not tool.is_safe_file_name(name), f'应拒绝不安全文件名: {name!r}'
    for name in ['model.int8.onnx', 'tokens.txt', 'sensevoice_v2-int8.onnx']:
        assert tool.is_safe_file_name(name), f'误拒合法文件名: {name!r}'

    with tempfile.TemporaryDirectory() as tmp:
        model_dir = _write_model_dir(Path(tmp))
        manifest = tool.build_manifest(model_dir)
        manifest['files'][1]['name'] = '../tokens.txt'
        try:
            tool.validate_manifest_structure(manifest)
        except ValueError as exc:
            assert '不安全' in str(exc), exc
        else:
            raise AssertionError('含上级路径的清单必须被拒绝')
    print('E_PATH_SAFETY_OK')


def duplicate_and_required_case() -> None:
    tool = load_model_tool()
    with tempfile.TemporaryDirectory() as tmp:
        model_dir = _write_model_dir(Path(tmp))
        manifest = tool.build_manifest(model_dir)
        duplicate = dict(manifest)
        duplicate['files'] = [manifest['files'][0], dict(manifest['files'][0], name='model.int8.onnx')]
        try:
            tool.validate_manifest_structure(duplicate)
        except ValueError as exc:
            assert '重复' in str(exc) or '必须包含' in str(exc), exc
        else:
            raise AssertionError('重复条目必须被拒绝')

        missing = dict(manifest)
        missing['files'] = [manifest['files'][0]]
        try:
            tool.validate_manifest_structure(missing)
        except ValueError as exc:
            assert '必须包含' in str(exc), exc
        else:
            raise AssertionError('缺少 tokens.txt 必须被拒绝')
    print('E_MANIFEST_STRUCTURE_OK')


def android_static_invariants() -> None:
    gradle = (ROOT / 'android' / 'app' / 'build.gradle.kts').read_text(encoding='utf-8')
    assert 'sherpaOnnxVersion = "1.13.8"' in gradle, 'sherpa-onnx 版本必须锁定 1.13.8'
    assert '633c24321e06b1fe79feafa03ea16cbc0f8a286641e2da3559bac91bdb13bd96' in gradle, \
        'sherpa-onnx AAR SHA256 必须固定'
    assert 'create("offline")' in gradle, '必须存在 offline flavor'
    assert 'implementation(files(sherpaAar))' in gradle, '必须通过本地 AAR 引入 sherpa-onnx'

    main_manifest = (ROOT / 'android' / 'app' / 'src' / 'main' / 'AndroidManifest.xml').read_text(encoding='utf-8')
    offline_manifest = (ROOT / 'android' / 'app' / 'src' / 'offline' / 'AndroidManifest.xml').read_text(encoding='utf-8')
    lan_manifest = (ROOT / 'android' / 'app' / 'src' / 'lan' / 'AndroidManifest.xml').read_text(encoding='utf-8')
    # D2 把 INTERNET 放进 main（局域网是主后端）。offline flavor 必须用
    # tools:node="remove" 显式移除：端侧识别不得有任何联网权限。
    # 合并后的真实权限由 `aapt dump permissions` 在 APK 上核对（见 README）。
    assert 'android.permission.INTERNET' in offline_manifest and 'tools:node="remove"' in offline_manifest, \
        'offline flavor 必须显式移除 INTERNET'
    assert 'android.permission.INTERNET' in lan_manifest, 'lan flavor 应声明 INTERNET'
    if 'android.permission.INTERNET' in main_manifest:
        # main 声明了就必须由 offline 显式移除，否则 offline 会带上联网权限
        assert 'tools:node="remove"' in offline_manifest, \
            'main 声明 INTERNET 时 offline 必须用 tools:node="remove" 覆盖'

    runtime = (ROOT / 'android' / 'app' / 'src' / 'main' / 'java' / 'com' / 'capswriter' / 'tkm' / 'ime'
               / 'OfflineRuntime.java').read_text(encoding='utf-8')
    assert 'getNoBackupFilesDir()' in runtime, '模型必须落在 app-private noBackupFilesDir'

    for name in ['OfflineAsrEngine.java', 'ModelInstaller.java', 'ModelManifestVerifier.java']:
        path = ROOT / 'android' / 'app' / 'src' / 'main' / 'java' / 'com' / 'capswriter' / 'tkm' / 'ime' / 'asr' / name
        assert path.is_file(), f'缺少 {name}'

    ime = (ROOT / 'android' / 'app' / 'src' / 'main' / 'java' / 'com' / 'capswriter' / 'tkm' / 'ime'
           / 'VoiceImeService.java').read_text(encoding='utf-8')
    assert 'OfflineAsrEngine' in ime and 'CommitGuard' in ime, 'IME 本地模式必须复用 CommitGuard 提交契约'

    try:
        tracked = subprocess.run(
            ['git', '-C', str(ROOT), 'ls-files'],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ).stdout.decode('utf-8', 'replace').splitlines()
    except (OSError, subprocess.CalledProcessError):
        tracked = []
    forbidden = [path for path in tracked if path.endswith(('.onnx', '.aar', '.bin'))]
    assert not forbidden, f'模型/二进制权重不得入库: {forbidden}'
    print('E_ANDROID_STATIC_INVARIANTS_OK')


def main() -> None:
    manifest_generation_case()
    manifest_tamper_case()
    path_safety_case()
    duplicate_and_required_case()
    android_static_invariants()
    print('ALL_E_TESTS_OK')


if __name__ == '__main__':
    main()
