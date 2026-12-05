# coding: utf-8
"""
识别结果处理模块

提供 ResultProcessor 类用于处理服务端返回的识别结果。
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Optional

from config_client import ClientConfig as Config
from core.client.state import console
from core.protocol import RecognitionMessage

from core.client.output.text_output import TextOutput
from core.tools.window_detector import get_active_window_info, window_signature
import keyboard
from . import logger

from core.client.udp.udp_broadcaster import broadcast_output_udp
from core.tools.zhconv import convert as zhconv_convert
from core.client.audio.file_manager import AudioFileManager
from core.client.llm.llm_write_md import write_llm_md

if TYPE_CHECKING:
    from core.client.state import ClientState
    from core.client.app import CapsWriterClient
    from core.client.hotword.manager import HotwordManager
    from core.client.diary.diary_writer import DiaryWriter



def _estimate_tokens(text: str) -> int:
    """估算文本的 token 数"""
    if not text:
        return 0
    chinese_chars = sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
    other_chars = len(text) - chinese_chars
    return int(chinese_chars / 1.5 + other_chars / 4)


async def _auto_enter(delay: float, target_signature: str = '') -> None:
    """延迟发送回车键。

    P0-4：按下前复核前台窗口。延迟窗口里用户可能已经切走，
    这时回车会落到别的窗口（例如聊天框发出去），必须取消。
    """
    await asyncio.sleep(delay)
    if target_signature:
        current = window_signature(get_active_window_info())
        if current != target_signature:
            logger.warning(
                f"自动回车已取消：焦点窗口已变化 "
                f"({target_signature!r} -> {current!r})")
            return
    keyboard.press_and_release('enter')
    logger.debug(f"自动回车已发送 (延迟 {delay}s)")


def _show_asr_error_toast(error: str) -> None:
    """显示识别失败：Win10+ 用右下角系统通知，否则回退项目浮动窗"""
    try:
        from core.ui.win_notify import show_asr_error_notification

        show_asr_error_notification(error)
    except Exception as e:
        logger.error(f"识别失败通知显示失败: {e}")


class ResultProcessor:
    """
    识别结果处理器
    
    负责处理服务端返回的识别结果：
    - 接收 WebSocket 消息
    - 执行热词替换
    - 可选地调用 LLM 进行润色
    - 输出最终文本
    - 保存录音和日记
    """
    
    def __init__(self, app: CapsWriterClient):
        """
        初始化结果处理器

        Args:
            app: 客户端 App 实例
        """
        self.app = app
        self._exit_event = asyncio.Event()
        self._loop = asyncio.get_running_loop()  # 保存事件循环引用
        self._error_notified: set[str] = set()  # 长语音逐段失败时只弹一次

    @property
    def state(self) -> ClientState:
        """快捷访问状态单例"""
        return self.app.state

    @property
    def ws(self) -> WebSocketManager:
        """快捷访问连接管理器"""
        return self.app.ws

    @property
    def hotword(self) -> HotwordManager:
        """快捷访问热词管理器"""
        return self.app.hotword

    @property
    def output(self) -> TextOutput:
        """快捷访问文本输出器"""
        return self.app.output

    @property
    def diary(self) -> DiaryWriter:
        """快捷访问日记写入器"""
        return self.app.diary

    def request_exit(self):
        """请求退出处理循环（线程安全）"""
        logger.info("收到退出请求，设置退出事件")

        # 线程安全地设置事件
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._exit_event.set)
            logger.debug("已通过 call_soon_threadsafe 设置退出事件")
        else:
            self._exit_event.set()
            logger.debug("已直接设置退出事件")
    
    def _format_llm_result(self, llm_result) -> str:
        """格式化 LLM 结果输出"""
        polished_text = llm_result.result
        role_name = llm_result.role_name
        processed = llm_result.processed
        token_count = llm_result.token_count
        generation_time = llm_result.generation_time  # 使用生成时间（从第一个 token 开始）

        polished_text = polished_text.replace('\n', ' ').replace('\r', ' ')
        max_display_length = 50
        if len(polished_text) > max_display_length:
            polished_text = polished_text[:max_display_length] + '...'

        role_label = f'[{role_name}]' if role_name else ''
        result_text = f'[green]{polished_text}[/green]' if processed else polished_text

        if token_count == 0 and polished_text:
            token_count = _estimate_tokens(polished_text)

        # 使用生成时间计算速度（更准确）
        if processed and generation_time > 0:
            speed = token_count / generation_time if token_count > 0 else 0
            speed_label = f'    {speed:.1f} tokens/s' if speed > 0 else ''
        else:
            speed_label = ''

        return f'    模型结果{role_label}：{result_text}{speed_label}'
    
    def _log_modifier_key_state(self) -> None:
        """
        检测并记录当前按下的所有键
        
        用于调试按键卡住问题。
        """
        try:
            import keyboard
            
            # 获取所有当前按下的键
            pressed_keys = keyboard._pressed_events
            
            # if pressed_keys:
            key_names = list(pressed_keys.keys())
            logger.debug(f"当前按下的键: {key_names}")
                
        except Exception as e:
            logger.debug(f"检测按键状态失败: {e}")
    
    async def start(self) -> None:
        """开启工作循环（含自动重联）"""
        while not self._exit_event.is_set():
            # 1. 尝试连接，失败则重试
            if not await self.ws.connect():
                await asyncio.sleep(2)
                continue

            # 2. 消息接收循环
            while not self._exit_event.is_set():
                try:
                    message = await self.ws.receive()
                    if message is None: break
                    await self._handle_message(message)
                except Exception as e:
                    logger.debug(f"连接异常中断: {e}")
                    break

            console.print(f'[bold red]已断开服务端连接[/bold red]\n')
            self._cleanup()
            

    async def _handle_message(self, message: Optional[RecognitionMessage]) -> None:
        """处理接收到的消息"""
        if message is None:
            return

        # P0-4 终态所有权：未知/迟到/重复 id 一律不触发副作用。
        # 代次由消息可选字段 generation 携带，缺省取 pending 中注册的代次（兼容旧帧）。
        if getattr(message, 'is_final', False):
            generation = getattr(message, 'generation', None)
            if generation is None:
                pending = self.state.pending_tasks.get(message.task_id)
                generation = pending[0] if pending else None
            if generation is None or not self.state.consume_final(message.task_id, generation):
                logger.debug(f"忽略无所有权/重复终态: {message.task_id}, gen={generation}")
                return

        # 终态成功判定：仅 status=ok 且非空文本可交付。
        # 空结果、引擎错误、no_input/no_speech/no_text/cancelled 都不得打字、
        # 回车、调用 LLM、发 UDP 或生成日记。
        deliverable = bool(message.text and message.text.strip())
        success = message.status == 'ok' and deliverable
        non_success = message.status in ('no_input', 'no_speech', 'no_text', 'cancelled')

        if not success:
            if message.status == 'failed' or (message.status == 'ok' and message.error):
                # 引擎异常（含旧服务端只填 error 的帧）：保持原 toast 行为
                logger.warning(f"服务端识别失败: {message.error}")
                if message.task_id not in self._error_notified:
                    self._error_notified.add(message.task_id)
                    console.print(f'    识别失败：{message.error}', style='bold red', markup=False)
                    _show_asr_error_toast(message.error)
            if non_success:
                # 分类终态：按状态显示，不当引擎异常（error 只是给旧端看的文案）
                label = {
                    'no_input': '无有效输入',
                    'no_speech': '未检测到语音',
                    'no_text': '识别未产出文本',
                    'cancelled': '已取消',
                }.get(message.status, message.status)
                logger.info(f"识别终态：{message.status}（{message.error or label}）")
                if message.task_id not in self._error_notified:
                    self._error_notified.add(message.task_id)
                    console.print(f'    {label}', style='yellow', markup=False)
            else:
                # status=ok 但文本空白：无可交付文本，不谎报引擎异常
                logger.info("识别终态：ok 但文本为空，无可交付内容")
                if message.task_id not in self._error_notified:
                    self._error_notified.add(message.task_id)
                    console.print('    无可交付文本', style='yellow', markup=False)
            if message.is_final:
                self._error_notified.discard(message.task_id)
                self.state.pop_audio_file(message.task_id)
            return

        if message.is_final:
            self._error_notified.discard(message.task_id)

        # 使用 text 字段（简单拼接结果，用于语音输入）
        text = message.text
        original_text = text  # 保存原始识别结果
        delay = message.time_complete - message.time_submit

        if message.is_final:
            logger.info(f"收到最终识别结果: {text}, 时延: {delay:.2f}s")
        else:
            logger.debug(
                f"接收到识别结果，文本: {text[:50]}{'...' if len(text) > 50 else ''}, "
                f"时延: {delay:.2f}s"
            )

        # 如果非最终结果，继续等待
        if not message.is_final:
            return

        # 繁体转换
        if Config.traditional_convert:
            try:
                text = zhconv_convert(text, Config.traditional_locale)
            except Exception as e:
                logger.warning(f"繁体转换失败: {e}")

        # 1. 音素检索，热词替换
        hotword_start = time.monotonic()
        correction_result = self.hotword.get_phoneme_corrector().correct(text, k=10)
        if Config.hot:
            text = correction_result.text

        # 2. 去掉末尾符号
        text = TextOutput.strip_punc(text)

        # 3. 正则替换
        text = self.hotword.get_rule_corrector().substitute(text)
        hotword_elapsed = time.monotonic() - hotword_start

        # 保存最近一次识别结果
        self.state.last_recognition_text = text

        # 控制台输出：时延 + 热词时延合并到一行
        hotword_label = f'  热词时延: {hotword_elapsed:.2f}s' if Config.hot else ''
        console.print(f'    转录时延：{delay:.2f}s{hotword_label}')

        # 先显示原始识别结果
        original_text_stripped = TextOutput.strip_punc(original_text)
        console.print(f'    识别结果：[green]{original_text_stripped}')

        # 如果发生了热词替换，显示替换后的结果
        if original_text_stripped != text:
            console.print(f'    热词替换：[cyan]{text}')
            logger.debug(f"热词替换后: {text[:50]}{'...' if len(text) > 50 else ''}")

        # 热词匹配情况
        matched_hotwords = correction_result.matches
        potential_hotwords = correction_result.similars

        # 1. 显示完全匹配/已替换的热词
        if matched_hotwords and Config.hot:
            # 提取热词文本 (现为 (原词, 热词, 分数))
            replaced_info = [f"{origin}->[green4]{hw}[/]" for origin, hw, score in matched_hotwords]
            console.print(f'    完全匹配：{", ".join(replaced_info)}')

        # 2. 潜在热词记录到 log
        if potential_hotwords and Config.hot:
            replaced_set = {hw for origin, hw, score in matched_hotwords}
            potential_matches = [(origin, hw, score) for origin, hw, score in potential_hotwords if hw not in replaced_set]
            if potential_matches:
                log_str = "; ".join([f"{origin}->{hw}({score:.2f})" for origin, hw, score in potential_matches])
                logger.debug(f"潜在热词: {log_str}")

        # P0-4：送字前复核前台窗口。录音开始时的窗口签名与当前不一致，
        # 说明用户已经切走；此时只预览，绝不自动上屏/回车/调 LLM。
        pending = self.state.pending_tasks.get(message.task_id) or ()
        target_signature = pending[1] if len(pending) > 1 else ''
        current_info = get_active_window_info()
        current_signature = window_signature(current_info)
        process_name = current_info.get('process_name', '')
        logger.debug(f"当前活动窗口: {process_name}")
        if target_signature and current_signature != target_signature:
            logger.warning(
                f"焦点窗口已变化，本次不自动上屏 "
                f"({target_signature!r} -> {current_signature!r})")
            console.print(
                f'    焦点已切到其他窗口，本次不自动上屏。识别结果：'
                f'[green]{TextOutput.strip_punc(original_text)}')
            return

        # 窗口兼容性检测
        paste = Config.paste
        if any(app.lower() == process_name.lower() for app in Config.paste_apps):
            paste = True
            logger.debug(f"检测到兼容性应用: {process_name}，使用粘贴模式")

        # 自动回车检测（把目标窗口签名带给延迟任务，按下前再复核一次）
        for app, delay in Config.enter_apps:
            if app.lower() == process_name:
                asyncio.create_task(_auto_enter(delay, current_signature))

        # LLM 处理和输出
        llm_result = None
        if Config.llm_enabled:
            llm_result = await self.app.llm.process_and_output(
                text,
                paste=paste,
                matched_hotwords=potential_hotwords  # 传递上下文热词给 LLM
            )
        else:
            await self.output.output(text, paste=paste)
            self.state.set_output_text(text)
            broadcast_output_udp(text)

        # 保存录音与写入 md 文件
        file_audio = None
        if Config.save_audio:
            # 重命名音频文件
            file_path = self.state.pop_audio_file(message.task_id)
            if file_path:
                file_manager = AudioFileManager()
                file_manager.file_path = file_path
                file_audio = file_manager.rename(text, message.time_start)

            # 写入日记
            self.diary.write(text, message.time_start, file_audio)

        # LLM 结果显示和保存
        if Config.llm_enabled and llm_result and llm_result.processed:
            console.print(self._format_llm_result(llm_result))
            write_llm_md(
                llm_result.input_text,
                llm_result.result,
                llm_result.role_name,
                message.time_start,
                file_audio
            )

        # 检测修饰键状态（调试用）
        self._log_modifier_key_state()

        console.line()
    
    def _cleanup(self) -> None:
        """清理资源"""
        self._error_notified.clear()
        # 连接断开：未完成的尝试一律作废（迟到结果不得交付、不得改写新连接的状态）
        invalidate = getattr(self.state, 'invalidate_attempts', None)
        if invalidate is not None:
            invalidated = invalidate('disconnected')
            if invalidated:
                logger.debug(f"连接断开，已作废 {invalidated} 个未完成尝试")
        if self.state.websocket is not None:
            try:
                if self.state.websocket.closed:
                    self.state.websocket = None
                    logger.debug("WebSocket 连接已清理")
            except Exception:
                self.state.websocket = None
