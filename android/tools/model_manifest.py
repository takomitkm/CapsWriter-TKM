#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模型清单工具：生成 / 签名 / 校验 sherpa-onnx SenseVoice 模型清单。

清单格式与 Android 侧 ModelManifestVerifier 严格一致：
  model-manifest.json   UTF-8 JSON（本工具固定输出 indent=2 + 末尾换行）
  model-manifest.sig    Base64(SHA256withRSA(manifest 原始字节))

用法：
  python model_manifest.py create --model-dir DIR [--model-id ID] [--model-version VER]
  python model_manifest.py sign --manifest model-manifest.json --private-key KEY.pem
  python model_manifest.py verify --model-dir DIR --manifest model-manifest.json \
      [--signature model-manifest.sig --public-key PUB.der]
  python model_manifest.py keygen --out-dir DIR

签名/验签依赖 openssl 命令行（本机 Git Bash 与 CI 均自带）；纯哈希校验不需要 openssl。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

FORMAT = "capswriter-model-manifest-v1"
MODEL_FILE = "model.int8.onnx"
TOKENS_FILE = "tokens.txt"
MAX_FILE_BYTES = 1024 * 1024 * 1024
MAX_FILES = 16

_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_MODEL_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}


def is_safe_file_name(name: str) -> bool:
    """与 Java ModelManifestVerifier.isSafeFileName 相同的规则。"""
    if not name or not _SAFE_NAME.match(name):
        return False
    if ".." in name or name.endswith(".") or name.endswith(" "):
        return False
    stem = name.split(".", 1)[0]
    return stem.upper() not in _WINDOWS_RESERVED


def sha256_of_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_manifest(model_dir: Path, model_id: str = "sensevoice-int8",
                   model_version: str = "2024-07-17",
                   files: list[str] | None = None) -> dict:
    if not _MODEL_VERSION.match(model_version):
        raise ValueError(f"非法 modelVersion: {model_version}")
    names = files if files is not None else [MODEL_FILE, TOKENS_FILE]
    if not names or len(names) > MAX_FILES:
        raise ValueError("文件条目数量非法")
    entries = []
    seen = set()
    for name in names:
        if not is_safe_file_name(name):
            raise ValueError(f"不安全的文件名: {name}")
        if name in seen:
            raise ValueError(f"重复的文件名: {name}")
        seen.add(name)
        path = model_dir / name
        if path.is_symlink():
            raise ValueError(f"拒绝符号链接: {name}")
        if not path.is_file():
            raise FileNotFoundError(f"缺少模型文件: {path}")
        size = path.stat().st_size
        if size < 0 or size > MAX_FILE_BYTES:
            raise ValueError(f"文件大小非法: {name}")
        entries.append({"name": name, "size": size, "sha256": sha256_of_file(path)})
    if MODEL_FILE not in seen or TOKENS_FILE not in seen:
        raise ValueError(f"清单必须包含 {MODEL_FILE} 和 {TOKENS_FILE}")
    return {
        "format": FORMAT,
        "modelId": model_id,
        "modelVersion": model_version,
        "files": entries,
    }


def manifest_bytes(manifest: dict) -> bytes:
    """固定序列化形式；签名对象就是这份字节。"""
    return (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def write_manifest(manifest: dict, path: Path) -> None:
    path.write_bytes(manifest_bytes(manifest))


def read_manifest(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError("清单根节点不是对象")
    return data


def validate_manifest_structure(manifest: dict, expected_model_id: str = "sensevoice-int8") -> None:
    if manifest.get("format") != FORMAT:
        raise ValueError(f"清单格式不支持: {manifest.get('format')!r}")
    if manifest.get("modelId") != expected_model_id:
        raise ValueError(f"模型 ID 不匹配: {manifest.get('modelId')!r}")
    version = manifest.get("modelVersion")
    if not isinstance(version, str) or not _MODEL_VERSION.match(version):
        raise ValueError(f"模型版本非法: {version!r}")
    files = manifest.get("files")
    if not isinstance(files, list) or not files or len(files) > MAX_FILES:
        raise ValueError("文件条目数量非法")
    seen = set()
    for item in files:
        if not isinstance(item, dict):
            raise ValueError("文件条目不是对象")
        name = item.get("name")
        if not isinstance(name, str) or not is_safe_file_name(name):
            raise ValueError(f"不安全的文件名: {name!r}")
        if name in seen:
            raise ValueError(f"重复的文件名: {name}")
        seen.add(name)
        size = item.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0 or size > MAX_FILE_BYTES:
            raise ValueError(f"文件大小非法: {name}={size!r}")
        digest = item.get("sha256")
        if not isinstance(digest, str) or not _SHA256.match(digest):
            raise ValueError(f"SHA256 格式非法: {name}")
    if MODEL_FILE not in seen or TOKENS_FILE not in seen:
        raise ValueError(f"清单必须包含 {MODEL_FILE} 和 {TOKENS_FILE}")


def verify_model_dir(model_dir: Path, manifest: dict, expected_model_id: str = "sensevoice-int8") -> None:
    """校验 manifest 结构与磁盘文件 size/SHA256（不验签）。"""
    validate_manifest_structure(manifest, expected_model_id)
    for item in manifest["files"]:
        path = model_dir / item["name"]
        if path.is_symlink():
            raise ValueError(f"{item['name']} 是符号链接")
        if not path.is_file():
            raise FileNotFoundError(f"缺少文件: {path}")
        if path.stat().st_size != item["size"]:
            raise ValueError(f"文件大小不符: {item['name']}")
        if sha256_of_file(path) != item["sha256"]:
            raise ValueError(f"文件 SHA256 不符: {item['name']}")


def _run_openssl(args: list[str]) -> None:
    try:
        subprocess.run(args, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except FileNotFoundError as exc:
        raise RuntimeError("找不到 openssl 命令") from exc
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"openssl 失败: {detail}") from exc


def sign_manifest(manifest_path: Path, private_key: Path, signature_path: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        raw_signature = Path(tmp) / "manifest.sig.bin"
        _run_openssl([
            "openssl", "dgst", "-sha256", "-sign", str(private_key),
            "-out", str(raw_signature), str(manifest_path),
        ])
        signature_path.write_text(
            base64.b64encode(raw_signature.read_bytes()).decode("ascii") + "\n",
            encoding="utf-8",
        )


def verify_signature(manifest_path: Path, public_key: Path, signature_path: Path) -> None:
    text = signature_path.read_text(encoding="utf-8").strip()
    try:
        raw = base64.b64decode(text, validate=True)
    except Exception as exc:  # noqa: BLE001 - 任何解码错误都视为非法签名
        raise ValueError("签名不是合法 Base64") from exc
    with tempfile.TemporaryDirectory() as tmp:
        raw_signature = Path(tmp) / "manifest.sig.bin"
        raw_signature.write_bytes(raw)
        _run_openssl([
            "openssl", "dgst", "-sha256", "-verify", str(public_key),
            "-signature", str(raw_signature), str(manifest_path),
        ])


def keygen(out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    private_key = out_dir / "sensevoice-manifest-key.pem"
    public_key = out_dir / "sensevoice-manifest-key.pub.der"
    _run_openssl([
        "openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048",
        "-out", str(private_key),
    ])
    _run_openssl([
        "openssl", "rsa", "-in", str(private_key), "-pubout", "-outform", "DER",
        "-out", str(public_key),
    ])
    return private_key, public_key


def _cmd_create(args: argparse.Namespace) -> int:
    model_dir = Path(args.model_dir)
    manifest = build_manifest(model_dir, args.model_id, args.model_version)
    out = Path(args.out) if args.out else model_dir / "model-manifest.json"
    write_manifest(manifest, out)
    print(f"written: {out}")
    for item in manifest["files"]:
        print(f"  {item['name']}: {item['size']} bytes sha256={item['sha256']}")
    return 0


def _cmd_sign(args: argparse.Namespace) -> int:
    manifest_path = Path(args.manifest)
    out = Path(args.out) if args.out else manifest_path.with_name("model-manifest.sig")
    sign_manifest(manifest_path, Path(args.private_key), out)
    print(f"written: {out}")
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    model_dir = Path(args.model_dir)
    manifest_path = Path(args.manifest)
    manifest = read_manifest(manifest_path)
    verify_model_dir(model_dir, manifest, args.model_id)
    if args.signature and args.public_key:
        verify_signature(manifest_path, Path(args.public_key), Path(args.signature))
    print("OK")
    return 0


def _cmd_keygen(args: argparse.Namespace) -> int:
    private_key, public_key = keygen(Path(args.out_dir))
    print(f"private: {private_key}")
    print(f"public:  {public_key}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SenseVoice 模型清单工具")
    sub = parser.add_subparsers(dest="command", required=True)

    create = sub.add_parser("create", help="生成 model-manifest.json")
    create.add_argument("--model-dir", required=True)
    create.add_argument("--model-id", default="sensevoice-int8")
    create.add_argument("--model-version", default="2024-07-17")
    create.add_argument("--out")
    create.set_defaults(func=_cmd_create)

    sign = sub.add_parser("sign", help="生成 Base64 SHA256withRSA 签名")
    sign.add_argument("--manifest", required=True)
    sign.add_argument("--private-key", required=True)
    sign.add_argument("--out")
    sign.set_defaults(func=_cmd_sign)

    verify = sub.add_parser("verify", help="校验清单与模型文件（可选验签）")
    verify.add_argument("--model-dir", required=True)
    verify.add_argument("--manifest", required=True)
    verify.add_argument("--model-id", default="sensevoice-int8")
    verify.add_argument("--signature")
    verify.add_argument("--public-key")
    verify.set_defaults(func=_cmd_verify)

    keygen_cmd = sub.add_parser("keygen", help="生成 RSA-2048 签名密钥对")
    keygen_cmd.add_argument("--out-dir", required=True)
    keygen_cmd.set_defaults(func=_cmd_keygen)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:  # noqa: BLE001 - CLI 边界统一打印错误
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
