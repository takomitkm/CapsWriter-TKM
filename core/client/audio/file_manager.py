# coding: utf-8
"""
音频文件管理模块

提供 AudioFileManager 类用于管理音频文件的创建、写入、完成和重命名。
支持 MP3（需要 FFmpeg）和 WAV 两种格式。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
import uuid
import wave
from os import makedirs
from pathlib import Path
from subprocess import DEVNULL, PIPE, Popen
from typing import Optional, Tuple, Union

import numpy as np

from config_client import ClientConfig as Config
from . import logger


# 音频文件句柄类型
AudioWriter = Union[Popen, wave.Wave_write]


class AudioFileManager:
    """
    音频文件管理器

    负责音频文件的完整生命周期管理：
    - 创建：根据是否安装 FFmpeg 选择 MP3 或 WAV 格式
    - 写入：将音频数据写入文件
    - 完成：关闭文件句柄
    - 重命名：根据识别文本重命名文件
    """

    SAMPLE_RATE = 48000

    def __init__(self):
        """初始化音频文件管理器"""
        self.file_path: Optional[Path] = None
        self.file_handle: Optional[AudioWriter] = None
        self.channels: int = 1
        self._pcm_chunks: list = []  # 可恢复 WAV 的 PCM16LE 累积块
        self._has_ffmpeg = shutil.which('ffmpeg') is not None
        # P0-2：录音过程中持续落盘的 PCM 与元数据（崩溃后可恢复）
        self._pcm_path: Optional[Path] = None
        self._meta_path: Optional[Path] = None
        self._pcm_handle = None
        self._meta: dict = {}
        self._written_bytes: int = 0
        self._last_checkpoint: float = 0.0

        if self._has_ffmpeg:
            logger.debug("检测到 FFmpeg，将使用 MP3 格式保存录音")
        else:
            logger.debug("未检测到 FFmpeg，将使用 WAV 格式保存录音")

    def create(self, channels: int, time_start: float) -> Tuple[Path, AudioWriter]:
        """
        创建音频文件

        Args:
            channels: 音频声道数
            time_start: 录音开始时间戳

        Returns:
            (文件路径, 文件写入句柄) 元组
        """
        self.channels = channels

        # 构建目录和文件名
        local_time = time.localtime(time_start)
        time_year = time.strftime('%Y', local_time)
        time_month = time.strftime('%m', local_time)
        time_ymdhms = time.strftime("%Y%m%d-%H%M%S", local_time)

        folder_path = Path() / time_year / time_month / 'assets'
        makedirs(folder_path, exist_ok=True)

        # 创建临时文件名
        file_path = tempfile.mktemp(prefix=f'({time_ymdhms})', dir=folder_path)
        file_path = Path(file_path)

        # P0-2：先建 .pcm.part（UUID 独占创建），录音期间持续写入并做检查点。
        # 即使进程崩溃，这个文件 + 元数据也能恢复出可播放的 WAV。
        self._pcm_path = folder_path / f'.({time_ymdhms}) {uuid.uuid4().hex[:12]}.pcm.part'
        self._meta_path = self._pcm_path.with_name(self._pcm_path.name + '.json')
        self._pcm_handle = open(self._pcm_path, 'xb')
        self._meta = {
            'version': 1,
            'status': 'recording',
            'created': time.time(),
            'time_start': float(time_start),
            'sample_rate': self.SAMPLE_RATE,
            'channels': int(channels),
            'bytes': 0,
            'chunks': 0,
        }
        self._written_bytes = 0
        self._last_checkpoint = time.monotonic()
        self._write_meta()

        if self._has_ffmpeg:
            # 使用 FFmpeg 输出 MP3
            file_path = file_path.with_suffix('.mp3')
            ffmpeg_command = [
                'ffmpeg', '-y',
                '-f', 'f32le',
                '-ar', str(self.SAMPLE_RATE),
                '-ac', str(channels),
                '-i', '-',
                '-b:a', '192k',
                str(file_path),
            ]
            file_handle = Popen(ffmpeg_command, stdin=PIPE, stdout=DEVNULL, stderr=DEVNULL)
            logger.debug(f"创建 MP3 文件: {file_path}")
        else:
            # 使用 wave 模块输出 WAV
            file_path = file_path.with_suffix('.wav')
            file_handle = wave.open(str(file_path), 'w')
            file_handle.setnchannels(channels)
            file_handle.setsampwidth(2)  # 16-bit
            file_handle.setframerate(self.SAMPLE_RATE)
            logger.debug(f"创建 WAV 文件: {file_path}")

        self.file_path = file_path
        self.file_handle = file_handle

        return file_path, file_handle

    def write(self, data: np.ndarray) -> None:
        """
        写入音频数据

        Args:
            data: 音频数据数组（float32 格式）
        """
        if self.file_handle is None:
            logger.warning("尝试写入数据但文件未打开")
            return

        # 可恢复 WAV：保留 PCM16LE，供 publish_wav 独立生成/校验
        pcm_bytes = (data * (2**15 - 1)).astype(np.int16).tobytes()
        self._pcm_chunks.append(pcm_bytes)
        if self._pcm_handle is not None:
            try:
                self._pcm_handle.write(pcm_bytes)
                self._written_bytes += len(pcm_bytes)
            except OSError as exc:
                logger.error(f"写入录音检查点失败: {exc}")
        self._maybe_checkpoint()

        if isinstance(self.file_handle, Popen):
            # FFmpeg 进程
            self.file_handle.stdin.write(data.tobytes())
            self.file_handle.stdin.flush()
        elif isinstance(self.file_handle, wave.Wave_write):
            # WAV 文件：转换 float32 -> int16
            int_data = (data * (2**15 - 1)).astype(np.int16).tobytes()
            self.file_handle.writeframes(int_data)

    def _write_meta(self) -> None:
        """原子写元数据（同目录临时文件 + os.replace + fsync）。"""
        if self._meta_path is None:
            return
        tmp = self._meta_path.with_name(self._meta_path.name + '.tmp')
        self._meta['bytes'] = self._written_bytes
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(self._meta, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self._meta_path)

    def _maybe_checkpoint(self) -> None:
        now = time.monotonic()
        if now - self._last_checkpoint < 1.0:
            return
        self._checkpoint()

    def _checkpoint(self) -> None:
        """刷 PCM 到磁盘并原子更新元数据。"""
        if self._pcm_handle is not None:
            try:
                self._pcm_handle.flush()
                os.fsync(self._pcm_handle.fileno())
            except OSError as exc:
                logger.error(f"刷新录音检查点失败: {exc}")
        try:
            self._write_meta()
        except OSError as exc:
            logger.error(f"更新录音元数据失败: {exc}")
        self._last_checkpoint = time.monotonic()

    @classmethod
    def recover_pending(cls, root: Path = None, limit: int = 200) -> dict:
        """扫描未完成的 .pcm.part，导出可播放的 WAV 并报告异常。

        只导出与元数据一致、按帧对齐、长度非零的样本；不猜格式。
        """
        root = Path(root) if root else Path.cwd()
        report = {'recovered': [], 'orphans': [], 'bad': []}
        try:
            parts = list(root.glob('**/*.pcm.part'))[:limit]
        except OSError as exc:
            logger.error(f"扫描录音恢复文件失败: {exc}")
            return report
        for part in parts:
            meta_path = part.with_name(part.name + '.json')
            if not meta_path.is_file():
                report['orphans'].append(str(part))
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding='utf-8'))
                rate = int(meta['sample_rate'])
                channels = int(meta['channels'])
                declared = int(meta.get('bytes', 0))
            except Exception:
                report['bad'].append(str(part))
                continue
            if rate <= 0 or channels <= 0:
                report['bad'].append(str(part))
                continue
            try:
                raw = part.read_bytes()
            except OSError:
                report['bad'].append(str(part))
                continue
            usable = min(len(raw), declared)
            frame_bytes = 2 * channels
            usable -= usable % frame_bytes
            if usable <= 0:
                report['orphans'].append(str(part))
                continue
            out = part.with_name(
                'recover-' + part.stem.strip('.').replace(' ', '_') + '.wav')
            try:
                with wave.open(str(out), 'wb') as w:
                    w.setnchannels(channels)
                    w.setsampwidth(2)
                    w.setframerate(rate)
                    w.writeframes(raw[:usable])
                with wave.open(str(out), 'rb') as w:
                    if w.getnframes() <= 0:
                        raise ValueError('0 frames')
            except Exception:
                report['bad'].append(str(part))
                continue
            report['recovered'].append(str(out))
        if any(report.values()):
            logger.warning(
                f"录音恢复扫描: 恢复 {len(report['recovered'])} 个, "
                f"孤立 {len(report['orphans'])} 个, 损坏 {len(report['bad'])} 个")
        return report

    def publish_wav(self) -> Optional[Path]:
        """独立生成可恢复 WAV：独占创建、写 PCM16LE、校验可读与样本数。

        不覆盖同名；失败返回 None 并保留已有文件。
        """
        part_bytes = b''
        if self._pcm_path is not None and self._pcm_path.is_file():
            try:
                part_bytes = self._pcm_path.read_bytes()
            except OSError:
                part_bytes = b''
        if not part_bytes and not self._pcm_chunks:
            return None
        base = self.file_path.parent if self.file_path else Path() / 'recover'
        base.mkdir(parents=True, exist_ok=True)
        for index in range(1000):
            candidate = base / f'recover-{int(time.time())}-{index:03d}.wav'
            try:
                with candidate.open('xb') as raw:
                    with wave.open(raw, 'wb') as w:
                        w.setnchannels(self.channels)
                        w.setsampwidth(2)
                        w.setframerate(self.SAMPLE_RATE)
                        if part_bytes:
                            # 以 .pcm.part 的实际落盘字节为准（检查点已 fsync），
                            # 内存中的 _pcm_chunks 只作为回退。
                            frame = 2 * max(1, self.channels)
                            usable = len(part_bytes) - (len(part_bytes) % frame)
                            w.writeframes(part_bytes[:usable])
                        else:
                            for chunk in self._pcm_chunks:
                                w.writeframes(chunk)
            except FileExistsError:
                continue
            except Exception as e:
                logger.error(f"生成可恢复 WAV 失败: {e}")
                try:
                    candidate.unlink()
                except OSError:
                    pass
                return None
            # 校验可读、样本数非零
            try:
                with wave.open(str(candidate), 'rb') as w:
                    if w.getnframes() <= 0:
                        logger.error("可恢复 WAV 样本数为 0")
                        candidate.unlink()
                        return None
            except Exception as e:
                logger.error(f"校验可恢复 WAV 失败: {e}")
                try:
                    candidate.unlink()
                except OSError:
                    pass
                return None
            return candidate
        return None

    def finish(self) -> Optional[Path]:
        """
        完成音频文件写入

        Returns:
            音频文件路径
        """
        if self.file_handle is None:
            return self.file_path

        # P0-2：完成时先做最后一次检查点并标记 complete，再关句柄
        try:
            self._checkpoint()
            self._meta['status'] = 'complete'
            self._write_meta()
        except Exception as exc:
            logger.error(f"完成录音检查点失败: {exc}")
        if self._pcm_handle is not None:
            try:
                self._pcm_handle.close()
            except OSError:
                pass
            self._pcm_handle = None

        try:
            if isinstance(self.file_handle, Popen):
                self.file_handle.stdin.close()
                logger.debug("FFmpeg 进程已关闭")
            elif isinstance(self.file_handle, wave.Wave_write):
                self.file_handle.close()
                logger.debug("WAV 文件已关闭")
        except Exception as e:
            logger.error(f"关闭音频文件时发生错误: {e}")
        finally:
            self.file_handle = None

        return self.file_path

    def rename(self, text: str, time_start: float) -> Optional[Path]:
        """
        根据识别文本重命名音频文件

        Args:
            text: 识别出的文本
            time_start: 录音开始时间戳

        Returns:
            重命名后的文件路径，如果失败返回 None
        """
        if self.file_path is None or not self.file_path.exists():
            logger.warning(f"文件不存在，无法重命名: {self.file_path}")
            return None

        # 构建新文件名
        time_ymdhms = time.strftime("%Y%m%d-%H%M%S", time.localtime(time_start))

        # 截取文本并清理非法字符
        text_clean = text[:Config.audio_name_len]
        text_clean = re.sub(r'[\\/:\"*?<>|]', ' ', text_clean)

        file_stem = f'({time_ymdhms}){text_clean}'
        new_path = self.file_path.with_name(file_stem + self.file_path.suffix)

        try:
            self.file_path.rename(new_path)
            logger.debug(f"音频文件已重命名: {self.file_path.name} -> {new_path.name}")
            self.file_path = new_path
            return new_path
        except Exception as e:
            logger.error(f"重命名音频文件失败: {e}")
            return self.file_path
