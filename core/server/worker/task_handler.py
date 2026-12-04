# coding: utf-8
"""
识别任务处理器

负责监听任务队列、执行识别流水线并将结果返回主进程。

公平调度：从不同客户端（socket）轮转取任务处理，防止文件转录淹没队列。
同 socket 内保持 FIFO 顺序，跨 socket 间轮转调度。
"""

from collections import OrderedDict, deque
from copy import deepcopy
from multiprocessing import Queue
from multiprocessing.managers import ListProxy
import queue
import time
from .pipeline import TaskPipeline
from ..state import WorkerState
from .gpu_boost import GpuBoostManager
from . import logger


class TaskBuffer:
    """按 (socket_id, task_id) 分组缓冲，支持跨 session 轮转出队。

    只按 task_id 分组时，两个连接使用同一个 UUID 会把音频混进同一会话，
    结果也可能回错客户端（P1-1）。
    """
    def __init__(self, state: WorkerState):
        self.state = state
        self._buffers: OrderedDict[tuple, deque] = OrderedDict()

    def enqueue(self, task):
        """将任务放入对应 (socket_id, task_id) 的缓冲尾部（同 session 内 FIFO）。
        首次遇到新 session 时预创建会话。"""
        key = (task.socket_id, task.task_id)
        if key not in self._buffers:
            self._buffers[key] = deque()
            self.state.get_session(task.task_id, task.socket_id, task.type)
        self._buffers[key].append(task)

    def pop(self):
        """取出最老 session 的下一个任务（跨 session 公平轮转，session 内 FIFO）。"""
        if not self._buffers:
            return None

        key, buf = next(iter(self._buffers.items()))
        task = buf.popleft()

        if not buf:
            del self._buffers[key]
        else:
            # 该 session 仍有待处理任务：移到末尾，让其他 session 轮到
            self._buffers.move_to_end(key)

        return task

    def cleanup_tasks(self):
        """清理已断开连接的 session 的缓冲任务。"""
        for key in list(self._buffers):
            if key not in self.state.sessions:
                logger.debug(f"清理断开连接的 session: {key[1][:8]}")
                del self._buffers[key]

    @property
    def is_empty(self) -> bool:
        return len(self._buffers) == 0


class TaskHandler:
    """
    任务处理器

    协调输入输出队列与识别引擎之间的任务流。
    支持跨 socket 公平轮转调度。
    """
    def __init__(self, queue_in: Queue, queue_out: Queue, sockets_id: ListProxy, state: WorkerState):
        self.queue_in = queue_in
        self.queue_out = queue_out
        self.sockets_id = sockets_id
        self.state = state

        self.recognizer = None
        self.punc_model = None
        self.aligner = None
        self.pipeline = None

        self.buffer = TaskBuffer(state)
        self.gpu_boost = GpuBoostManager(state)
        # 首次失败即终结的任务：键 (socket_id, task_id)，迟到片一律丢弃，
        # 不重建会话、不改写结果。值为该任务所属 socket_id，连接清理时连带解除。
        self._failed_tasks: dict[tuple, str] = {}

    def set_engine(self, recognizer, punc_model=None, aligner=None):
        """注入识别引擎实例并初始化管线"""
        self.recognizer = recognizer
        self.punc_model = punc_model
        self.aligner = aligner
        self.pipeline = TaskPipeline(recognizer, punc_model, aligner, self.state)

    def drain_queue(self) -> bool:
        """Drain 队列中所有任务到缓冲区。Returns: False = 退出信号。"""
        while True:
            # 获取任务
            try:
                if self.buffer.is_empty:
                    task = self.queue_in.get(timeout=1)
                else:
                    task = self.queue_in.get(timeout=0.02)
            except queue.Empty:
                if self.buffer.is_empty:
                    self.cleanup_engines()
                    continue
                else:
                    return True
            except InterruptedError:
                continue
            
            # 判断退出信号
            if task is None:
                return False

            # 已失败终结的任务：丢弃迟到片，不重建会话
            if self.is_failed_task(task.socket_id, task.task_id):
                logger.debug(f"丢弃已失败任务的迟到片: {task.task_id[:8]}")
                continue

            # 跳过已断开连接客户端的任务
            if task.socket_id not in self.sockets_id:
                logger.debug(f"跳过断连客户端任务: {task.task_id[:8]}")
                continue

            # 任务进入缓冲区
            self.buffer.enqueue(task)

    def is_failed_task(self, socket_id: str, task_id: str) -> bool:
        """该 (socket_id, task_id) 是否已被终结（首个不可恢复失败后，迟到片丢弃）。"""
        key = (socket_id, task_id)
        sid = self._failed_tasks.get(key)
        if sid is None:
            return False
        # 连接已断连则锁定不再滞留
        if sid not in self.sockets_id:
            self._failed_tasks.pop(key, None)
            return False
        return True

    def cleanup(self):
        """清理断连 socket 的缓冲任务和 session。"""
        self.state.cleanup_sessions(self.sockets_id)
        self.buffer.cleanup_tasks()
        # 失败锁定只随所属连接解除：连接已断则不再需要滞留
        stale = [key for key, sid in self._failed_tasks.items() if sid not in self.sockets_id]
        for tid in stale:
            self._failed_tasks.pop(key, None)

    def cleanup_engines(self):
        """闲置资源清理：对齐器卸载 + GPU 加速取消。"""
        if self.pipeline and self.pipeline.aligner:
            self.pipeline.aligner.check_idle()
        self.gpu_boost.check_idle()

    def handle_command_task(self, task):
        """处理命令任务。"""
        self.gpu_boost.handle_command(task)

    def handle_audio_task(self, task):
        """处理音频识别任务。

        首个不可恢复失败即失败：发终帧、移除会话，迟到的片不再能改写结果。
        """
        # 已终结任务的迟到片：直接丢弃，不重建会话、不产生第二帧
        if self.is_failed_task(task.socket_id, task.task_id):
            logger.debug(f"丢弃已失败任务的迟到片: {task.task_id[:8]}")
            return

        try:
            result = self.pipeline.process(task)
            # 中间帧清掉上一段的残留错误；终帧保留 pipeline 填写的终态分类
            if not task.is_final:
                result.error = ''
        except Exception as e:
            # 客户端在等这一单的回执，只记日志不发帧就等于让它永久干等
            logger.error(f"识别任务失败: {task.task_id[:8]}: {e}", exc_info=True)
            result = self.state.get_session(task.task_id, task.socket_id, task.type).result
            result.time_start, result.time_submit = task.time_start, task.time_submit
            result.time_complete = time.time()
            # 首个不可恢复失败即终结本次尝试：不把可变累积结果塞入成功式错误帧，
            # 后续迟到片会因会话已移除而各自独立终结
            result.is_final = True
            result.status = 'failed'
            result.code = getattr(e, 'code', 'engine_error')
            result.error = f"{type(e).__name__}: {e}"
            self._failed_tasks[(task.socket_id, task.task_id)] = task.socket_id
        # Queue 在后台序列化，会话结果必须先快照，避免被后续分片改写。
        self.queue_out.put(deepcopy(result))
        if result.is_final:
            self.state.sessions.pop((task.socket_id, task.task_id), None)

    def loop(self):
        """核心任务循环：drain 队列 → 清理断连 → 轮转执行一个。"""
        logger.info("TaskHandler 开始工作循环 (公平调度)")

        while True:
            try:
                if not self.drain_queue():
                    break

                task = self.buffer.pop()
                if task is None:
                    continue

                # 根据任务类型分派
                if task.type == 'cmd':
                    self.handle_command_task(task)
                else:
                    self.handle_audio_task(task)

                self.cleanup()
            except InterruptedError:
                continue
            except Exception as e:
                logger.error(f"任务执行出错: {str(e)}", exc_info=True)

        logger.info("TaskHandler 工作循环结束")
