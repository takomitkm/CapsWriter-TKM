# coding: utf-8
import re
import json
import shutil
import uuid
from pathlib import Path
from typing import Dict, Any

from config_client import ClientConfig as Config
from core.tools import srt_from_txt
from core.protocol import RecognitionMessage
from . import logger

class ResultHandler:
    """结果处理器：负责文本格式化和文件保存"""

    @staticmethod
    def count_units(text: str) -> int:
        """统计切分单位：中日韩字符按字计，其余文本按空格分词计"""
        cjk = sum(1 for ch in text if '一' <= ch <= '鿿')
        words = len([w for w in re.split(r'\s+', text)
                     if w and not all('一' <= c <= '鿿' for c in w)])
        return cjk + words

    @classmethod
    def smart_split(cls, text: str, min_units: int = 3) -> str:
        """
        智能分行功能（两遍处理）
        1. 保留标点符号；英文标点需后跟空格才切分（避免 3.14 被切分）
        2. 第一遍只按强标点（。？.?!）切句，缩写点（如 Philip H. 的 H.）不切
        3. 第二遍在句内按弱标点（，,）分行：两侧片段都超过 min_units 才断，
           任一侧太短（英文按词、中文按字计数）就并入相邻片段
        """
        # 第一遍：按强标点切句
        parts = re.split(r'([。？]|[.?!](?:\s+|$))', text)
        sentences, buffer = [], ""
        for part in parts:
            clean_part = part.strip()
            if clean_part and clean_part in '。？.?!':
                buffer += part
                # 缩写点不切行：单个大写字母（如 Philip H. 的 H.）或常见头衔缩写（如 Dr.）
                if re.search(r'(?:^|\s)(?:[A-Z]|Dr|Mr|Mrs|Ms|Prof|St|Jr|Sr|vs|etc)\.\s*$', buffer):
                    continue
                sentences.append(buffer)
                buffer = ""
            else:
                buffer += part
        if buffer.strip():
            sentences.append(buffer)

        # 第二遍：句内按弱标点分行，两侧都够长才断
        lines = []
        for sent in sentences:
            parts = re.split(r'([，,](?:\s+|$))', sent)
            segs = []
            for i in range(0, len(parts), 2):
                segs.append(parts[i] + (parts[i + 1] if i + 1 < len(parts) else ''))
            for i, seg in enumerate(segs):
                lines.append(seg)
                nxt = segs[i + 1] if i + 1 < len(segs) else None
                if nxt is None or not seg.rstrip().endswith(('，', ',')):
                    continue  # 句末（强标点结尾）或最后一个片段，已断
                if cls.count_units(seg) > min_units and cls.count_units(nxt) > min_units:
                    continue  # 两侧都够长，保持断行
                # 任一侧太短，并入下一片段
                segs[i + 1] = seg + segs[i + 1]
                lines.pop()

        return "\n".join(lines)

    @classmethod
    def save_results(cls, file: Path, message: RecognitionMessage) -> str:
        """
        保存转录结果：在目标父目录建本次唯一结果子目录，
        所有工件写入校验后原子发布；不覆盖已有同名文件，失败不发布、清理本次临时文件。

        Returns:
            split_text: 切分后的文本（用于显示）
        """
        text_display = message.text
        text_accu = message.text_accu if message.text_accu else message.text
        text_split = cls.smart_split(text_accu)
        timestamps = message.timestamps
        tokens = message.tokens

        # 唯一结果子目录：每次转录一个独立目录，杜绝同名覆盖与删除既有文件
        result_dir = file.with_suffix(f'.result.{uuid.uuid4().hex[:8]}')
        staging = result_dir.parent / (result_dir.name + '.tmp')

        # 各工件在 staging 中的最终目标名
        merge_name = 'merge.txt'
        txt_name = 'transcript.txt'
        json_name = 'result.json'
        srt_name = 'subtitle.srt'

        try:
            staging.mkdir(parents=True, exist_ok=False)

            # 1. 保存 merge.txt
            if Config.file_save_merge:
                (staging / merge_name).write_text(text_accu, encoding='utf-8')
                logger.debug(f"保存合并文本: {staging / merge_name}")

            # 2. 保存 txt
            if Config.file_save_txt:
                (staging / txt_name).write_text(text_split, encoding='utf-8')
                logger.debug(f"保存切分文本: {staging / txt_name}")

            # 3. 保存 json
            if Config.file_save_json:
                with open(staging / json_name, 'w', encoding='utf-8') as f:
                    json.dump({'timestamps': timestamps, 'tokens': tokens}, f, ensure_ascii=False)
                logger.debug(f"保存 JSON 结果: {staging / json_name}")

            # 4. 生成 srt
            if Config.file_save_srt:
                # 构建 words 信息（无需依赖 json 文件；词只有 start，结束时刻在组句时生成）
                words = [{'word': token.replace('@', ''), 'start': timestamp}
                         for (timestamp, token) in zip(timestamps, tokens)]
                text_lines = text_split.splitlines()
                srt_from_txt.generate_srt_file(words, text_lines, staging / srt_name)

            # 5. 全部工件就位后原子发布：临时目录重命名为结果目录
            try:
                staging.rename(result_dir)
            except OSError:
                # 同名结果目录已存在（极端情况）：换一个目录名，绝不覆盖
                alt = file.with_suffix(f'.result.{uuid.uuid4().hex[:8]}')
                staging.rename(alt)
                logger.warning(f"结果目录重名，已改为 {alt.name}")
                result_dir = alt
            logger.debug(f"转录结果已发布: {result_dir}")
        except Exception as e:
            # 失败不发布：清理本次临时文件，保留原媒体与上次结果
            logger.error(f"保存转录结果失败: {e}", exc_info=True)
            try:
                if staging.exists():
                    shutil.rmtree(staging)
            except Exception as rm_err:
                logger.warning(f"清理临时结果目录失败: {rm_err}")
            if message.text:
                logger.warning("内存中有完整文本，可手动导出")

        return text_display
