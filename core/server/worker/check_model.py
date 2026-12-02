# coding: utf-8
"""
模型检查模块

检查配置的语音模型文件是否存在，如果不存在则提供下载链接。
"""

import sys
from pathlib import Path

from config_server import ServerConfig as Config
from config_server import ModelPaths, ModelDownloadLinks
from core.server.state import console
from . import logger


def _effective_firedasr_paths():
    """按实际生效的 FireRedOnnxArgs 计算需要检查的文件（含 graph/use_vad 差异）。

    与 chain/aed_ort.py 的 _paths 保持同一命名规则：
    mixed -> encoder.f32.onnx + decoder.int8.onnx；
    其他 graph -> encoder.<graph>.onnx + decoder.<graph>.onnx。
    """
    from config_server import FireRedOnnxArgs as A
    model_dir = Path(A.model_dir)
    suffix = {"int8": "int8.onnx", "f32": "f32.onnx", "f16": "f16.onnx"}
    if A.graph == 'mixed':
        enc_sfx, dec_sfx = suffix['f32'], suffix['int8']
    else:
        enc_sfx = dec_sfx = suffix.get(A.graph, f'{A.graph}.onnx')
    required = [
        Path(A.python_exe),
        Path(A.punc_dir),
        model_dir / f'encoder.{enc_sfx}',
        model_dir / f'decoder.{dec_sfx}',
        model_dir / 'tokens.txt',
    ]
    # use_vad=false 时不要求 VAD 文件
    if A.use_vad and A.vad_dir:
        required.append(Path(A.vad_dir))
    return model_dir, required


def _effective_crispasr_paths():
    from config_server import CrispAsrQwen3Args as A
    return Path(A.model_path).parent, [Path(A.exe_path), Path(A.model_path)]




def check_model() -> None:
    """
    根据配置的模型类型检查所需的模型文件是否存在
    
    如果模型文件不存在，显示错误信息和下载链接后退出程序。
    
    Raises:
        SystemExit: 当模型类型不支持或模型文件缺失时退出
    """
    model_type = Config.model_type.lower()
    logger.debug(f"检查模型文件, 类型: {model_type}")

    # 根据模型类型确定需要检查的文件
    if model_type == 'fun_asr_nano':
        model_dir = ModelPaths.fun_asr_nano_gguf_dir
        required_files = [
            ModelPaths.fun_asr_nano_gguf_encoder_adaptor,
            ModelPaths.fun_asr_nano_gguf_ctc,
            ModelPaths.fun_asr_nano_gguf_llm_decode,
            ModelPaths.fun_asr_nano_gguf_token,
        ]
    elif model_type == 'sensevoice':
        model_dir = ModelPaths.sensevoice_dir
        required_files = [
            ModelPaths.sensevoice_encoder,
            ModelPaths.sensevoice_decoder,
            ModelPaths.sensevoice_tokenizer,
        ]
    elif model_type == 'paraformer':
        model_dir = ModelPaths.paraformer_dir
        required_files = [
            ModelPaths.paraformer_model,
            ModelPaths.paraformer_tokens,
        ]
    elif model_type == 'qwen_asr':
        model_dir = ModelPaths.qwen3_asr_gguf_dir
        required_files = [
            ModelPaths.qwen3_asr_gguf_encoder_frontend,
            ModelPaths.qwen3_asr_gguf_encoder_backend,
            ModelPaths.qwen3_asr_gguf_llm_decode,
        ]
    elif model_type == 'firedasr_onnx':
        # 按实际生效的 FireRedOnnxArgs（env/yaml 可覆盖）检查，而不是固定 ModelPaths
        model_dir, required_files = _effective_firedasr_paths()
    elif model_type == 'crispasr_qwen3':
        # 按实际生效的 CrispAsrQwen3Args 检查
        model_dir, required_files = _effective_crispasr_paths()
    elif model_type == 'mimo_api':
        # 云端引擎没有本地模型文件，只检查密钥
        from config_server import MimoApiArgs
        if not MimoApiArgs.api_key:
            console.print('''
    [bold red]MiMo 云端引擎缺少 API 密钥[/bold red]

    请在以下任一位置配置密钥后重启服务端：
      1. 环境变量 MIMO_API_KEY
      2. config_local.yaml：
         mimo:
           api_key: '你的密钥'

            ''', style='bright_red')
            input('按回车退出')
            sys.exit(1)
        # 有密钥：无本地文件需要检查，直接通过
        logger.info("模型文件检查通过 (mimo_api)")
        console.print('[green4]模型文件检查通过 (mimo_api)', end='\n\n')
        return
    else:
        error_msg = f"不支持的模型类型: {Config.model_type}"
        logger.error(error_msg)
        console.print(f'''
    [bold red]不支持的模型类型：{Config.model_type}[/bold red]

    请在 config_server.py 中将 ServerConfig.model_type 设置为：
    - 'fun_asr_nano'
    - 'sensevoice'
    - 'paraformer'
    - 'qwen_asr'
    - 'firedasr_onnx'
    - 'crispasr_qwen3'
    - 'mimo_api'

        ''', style='bright_red')
        input('按回车退出')
        sys.exit(1)

    # 检查所有必需的文件
    missing_files = []
    for file_path in required_files:
        if not file_path.exists():
            missing_files.append(file_path)
            logger.warning(f"模型文件缺失: [bold yellow]{file_path}[/bold yellow]")

    # 如果有缺失的文件，显示错误信息并提供下载链接
    if missing_files:
        logger.error(f"模型文件检查失败，共 {len(missing_files)} 个文件缺失")
        error_msg = f'\n[bold red]未能找到模型文件[/bold red]\n\n'
        error_msg += f'当前配置的模型类型：[bold yellow]{model_type}[/bold yellow]\n\n'
        for file_path in missing_files:
            error_msg += f'未找到：[bold yellow]{file_path.name}[/bold yellow]\n'

        # 检查是否有文件被错放到上级目录
        for parent in model_dir.parents:
            if any((parent / fp.name).exists() for fp in missing_files):
                error_msg += f'\n模型文件似乎错放到了上级目录，请确保放到：[bold yellow]{model_dir}[/bold yellow]\n'
                break

        # 提供下载与放置说明
        if model_type in ('firedasr_onnx', 'crispasr_qwen3'):
            error_msg += f'\n下载与放置说明：\n'
            error_msg += f'[cyan]docs/引擎扩展-FireRed与CrispASR.md[/cyan]\n\n'
        else:
            error_msg += f'\n模型发布页面：\n'
            error_msg += f'[cyan]{ModelDownloadLinks.models_page}[/cyan]\n\n'

        error_msg += f'请根据说明，将模型放到 [cyan]{ModelPaths.model_dir}[/cyan] 下的正确目录\n'
        error_msg += '\n'
        
        logger.error(error_msg)
        input('按回车退出')
        sys.exit(1)

    # 所有必需文件检查通过
    logger.info(f"模型文件检查通过 ({model_type})")
    console.print(f'[green4]模型文件检查通过 ({model_type})', end='\n\n')
