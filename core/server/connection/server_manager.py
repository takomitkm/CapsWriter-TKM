# coding: utf-8
"""
WebSocket 管理器 (SocketManager)

负责维护 ASR 服务器的异步通讯层，包括 WebSocket Server 的生命周期管理、
心跳监控、数据发送任务的编排。
"""

import asyncio
import functools
import logging
import websockets
from config_server import ServerConfig as Config
from .ws_recv import ws_recv
from .ws_send import ws_send
from .. import logger # Server module logger


# 普通 TCP 端口探测（例如 Test-NetConnection）不会发送 WebSocket 握手。
# websockets 默认会为每次此类探测打印完整异常栈；连接本身无害且服务状态正常，
# 因此仅关闭底层协议库的握手噪声。真正的启动、端口和业务错误仍由项目 logger 记录。
_websocket_protocol_logger = logging.getLogger('voxcaps.websockets.server')
_websocket_protocol_logger.setLevel(logging.CRITICAL)


class SocketManager:
    """
    WebSocket 网络管理器
    
    负责拉起并维护 WebSocket Server 以及识别结果的异步发送任务。
    """
    def __init__(self, app):
        self.app = app
        self._is_running = False
        self._server = None  # websockets.serve 返回的 server 对象
        self._v2 = None      # LAN v2 端点（v2_enabled 时才创建）
        self._v2_task = None # v2 端点的监听协程

    def _check_port(self):
        """检查端口可用性"""
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((Config.addr, int(Config.port)))
                return True
            except socket.error:
                logger.error(f"端口冲突：{Config.addr}:{Config.port} 已被占用，请检查是否已有服务端正在运行。")
                return False

    async def start(self):
        """
        启动 WebSocket 网络服务
        """
        if self._is_running: return
        
        # 0. 启动前自检环境
        if not self._check_port():
            input("\n按回车键退出...")
            return 

        self._is_running = True

        loop = self.app.loop
        
        # 1. 优化守护线程执行器 (防止阻塞事件循环)
        from core.tools.daemon_executor import SimpleDaemonExecutor
        loop.set_default_executor(SimpleDaemonExecutor())

        # 2. 准备连接处理器 (注入 app 引用)
        handler = functools.partial(ws_recv, app=self.app)

        # 3. 启动服务
        logger.info(f"正在拉起 WebSocket 服务 (监听: {Config.addr}:{Config.port})")
        
        async with websockets.serve(
            handler,
            Config.addr,
            Config.port,
            subprotocols=["binary"],
            # v1 单帧上限：6 MiB base64 + JSON 包装余量（P1-1 输入上限）。
            # 上层 ws_recv.validate_v1_message 还会再做严格校验。
            max_size=8 * 1024 * 1024,
            logger=_websocket_protocol_logger,
        ) as server:
            self._server = server  # 保存 server 引用，用于外部关闭

            # 3.5 按需拉起 LAN v2 端点（默认关闭；配置/证书有问题只记日志，不影响主服务）
            self._start_v2_if_enabled()

            # 4. 进入识别结果发送循环 (作为主阻塞任务)
            logger.info("WebSocket 发送协程已就绪")
            await ws_send(self.app)
            
        self._is_running = False
        logger.info("SocketManager: WebSocket 服务已退出")

    def _start_v2_if_enabled(self):
        """v2_enabled 为真时拉起 LAN v2 端点，并把任务提交/结果回传接到主流程。

        失败不阻断主服务：v2 是可选的移动端通道，配置错误时只记错误日志。
        """
        if not getattr(Config, 'v2_enabled', False):
            return
        try:
            from .v2_asr import V2AsrEndpoint, settings_from_config
        except ImportError as e:
            logger.error(f"LAN v2 模块导入失败，v2 不启动: {e}")
            return

        settings = settings_from_config(Config)
        try:
            settings.validate()
        except Exception as e:
            logger.error(f"LAN v2 配置无效，v2 不启动: {e}")
            return

        def submit_task(task):
            # 与 ws_recv 同一条队列：v2 任务直接进识别流水线
            self.app.state.queue_in.put(task)

        # v2 连接也要进跨进程 sockets_id 列表，否则 worker 会把任务当成
        # 「断连客户端任务」直接丢弃（task_handler 用 socket_id 判定存活）。
        sockets_id = self.app.state.sockets_id

        def register_socket(socket_id):
            if sockets_id is None:
                return
            try:
                if socket_id not in sockets_id:
                    sockets_id.append(socket_id)
            except Exception as e:
                logger.debug(f"注册 v2 socket_id 失败（忽略）: {e}")

        def unregister_socket(socket_id):
            if sockets_id is None:
                return
            try:
                if socket_id in sockets_id:
                    sockets_id.remove(socket_id)
            except Exception as e:
                logger.debug(f"注销 v2 socket_id 失败（忽略）: {e}")

        endpoint = V2AsrEndpoint(
            settings,
            submit_task=submit_task,
            register_socket=register_socket,
            unregister_socket=unregister_socket,
        )
        self._v2 = endpoint

        async def run():
            try:
                await endpoint.start()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"LAN v2 监听失败: {e}", exc_info=True)

        self._v2_task = self.app.loop.create_task(run())
        logger.info(
            f"LAN v2 端点已启用（{settings.addr}:{settings.port}，"
            f"{'WSS' if settings.certfile else 'loopback-ws'}）"
        )

    def get_v2_endpoint(self):
        """供 ws_send 把识别结果回传给 v2 连接。"""
        return self._v2

    def stop(self):
        """停止 WebSocket 网络服务"""
        # 主动关闭 WebSocket 服务器，让 ws_send 的 await 尽快返回
        if self._server:
            self._server.close()
        # 停止 v2 监听（request_stop 是同步的，可在同步收尾里调用）
        if self._v2 is not None:
            try:
                self._v2.request_stop()
            except Exception as e:
                logger.debug(f"停止 LAN v2 端点时出错（忽略）: {e}")
        self._is_running = False
