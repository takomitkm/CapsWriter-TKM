package com.capswriter.tkm.ime.net;

import java.io.BufferedInputStream;
import java.io.BufferedOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;

import javax.net.ssl.SSLSocket;
import javax.net.ssl.SSLSocketFactory;

import org.json.JSONException;
import org.json.JSONObject;

/**
 * LAN v2 客户端（骨架）。
 *
 * 与 PC 端 {@code core/server/connection/v2_asr.py} 的对应关系：
 * <pre>
 *   握手      Sec-WebSocket-Protocol: capswriter-asr.v2  +  auth 帧（token）
 *   开始任务   start  {id, source:'mic', pcm:'f32le', sample_rate:16000, channels:1}
 *   送音频    chunk  {id, seq(从1递增), data(base64 f32le)}
 *   结束      end    {id, seq(下一个序号)}
 *   取消      cancel {id}
 *   收结果    final  {id, status, code, text, error, duration_ms}
 * </pre>
 *
 * 设计要点：
 *  - TLS 走证书指纹固定（{@link CertPin}），不依赖系统 CA，也不校验主机名；
 *  - 认证用协议内的 auth 帧（token），**不是** HTTP Authorization 头：
 *    PC 端虽然也支持头认证，但 auth 帧能拿到 auth_ok 里的 cert_sha256 做二次核对；
 *  - 单连接同时只有一个活动任务，与服务端约束一致；
 *  - 所有 IO 都在后台线程，主线程只调 send* 方法。
 */
public class SocketManager {

    /** 连接与事件回调。 */
    public interface Listener {
        /** 连接建立且认证通过（auth_ok 已收到，cert_sha256 已核对）。 */
        void onAuthenticated(String certSha256);

        /** 服务端确认 start。 */
        void onStartAck(String taskId);

        /** 进度帧（只有进度，没有文本）。 */
        void onPartial(V2Protocol.Partial partial);

        /** 终态结果（每个 task 最多一帧）。 */
        void onFinal(V2Protocol.FinalResult result);

        /** 协议/网络错误。 */
        void onError(String code, String message);

        /** 连接已关闭。 */
        void onClosed();
    }

    /** 服务端地址与配对信息。 */
    public static final class Config {
        public final String host;
        public final int port;
        public final String token;
        /** 配对时记录的证书 SHA-256 指纹。 */
        public final String certSha256;
        public final String language;
        public final String context;

        public Config(String host, int port, String token, String certSha256,
                      String language, String context) {
            this.host = host;
            this.port = port;
            this.token = token == null ? "" : token;
            this.certSha256 = certSha256 == null ? "" : certSha256;
            this.language = language;
            this.context = context;
        }
    }

    private static final int CONNECT_TIMEOUT_MS = 8000;
    private static final int READ_TIMEOUT_MS = 20000;
    private static final int AUTH_TIMEOUT_MS = 10000;

    private final Config config;
    private final Listener listener;
    private final ChunkSequencer sequencer = new ChunkSequencer();
    /** 认证完成信号：connect() 必须等到 auth_ok 才返回，否则 startTask 会被服务端拒。 */
    private final CountDownLatch authLatch = new CountDownLatch(1);

    private final AtomicBoolean closed = new AtomicBoolean(false);
    private volatile Socket socket;
    private volatile OutputStream out;
    private volatile InputStream in;
    private volatile Thread readerThread;

    private volatile String activeTaskId;
    private volatile boolean authenticated;
    private volatile String negotiatedCertSha256 = "";

    public SocketManager(Config config, Listener listener) {
        this.config = config;
        this.listener = listener;
    }

    /** 当前活动任务 id（没有则为空串）。 */
    public String activeTaskId() {
        String id = activeTaskId;
        return id == null ? "" : id;
    }

    /** 是否已认证。 */
    public boolean isAuthenticated() {
        return authenticated;
    }

    /** 服务端在 auth_ok 中回报的证书指纹。 */
    public String negotiatedCertSha256() {
        return negotiatedCertSha256;
    }

    /**
     * 连接 + 握手 + 认证。阻塞调用（应在后台线程执行）。
     *
     * @throws IOException 连接/握手/认证失败
     */
    public void connect() throws IOException {
        final SSLSocketFactory factory;
        try {
            factory = CertPin.socketFactory(config.certSha256);
        } catch (Exception e) {
            throw new IOException("初始化 TLS 失败: " + e.getMessage(), e);
        }
        SSLSocket ssl = (SSLSocket) factory.createSocket();
        ssl.connect(new InetSocketAddress(config.host, config.port), CONNECT_TIMEOUT_MS);
        ssl.setSoTimeout(READ_TIMEOUT_MS);
        ssl.startHandshake();
        this.socket = ssl;

        BufferedInputStream input = new BufferedInputStream(ssl.getInputStream());
        BufferedOutputStream output = new BufferedOutputStream(ssl.getOutputStream());
        this.in = input;
        this.out = output;

        String key = WebSocketCodec.newKey();
        String request = WsHandshake.buildRequest(config.host, config.port, "/", key, V2Protocol.PROTOCOL);
        output.write(request.getBytes("US-ASCII"));
        output.flush();

        WsHandshake.Response response = WsHandshake.readResponse(input);
        WsHandshake.verify(response, key, V2Protocol.PROTOCOL);

        // 认证：协议内 auth 帧
        sendText(V2Protocol.authFrame(config.token));

        Thread t = new Thread(this::readLoop, "capswriter-v2-reader");
        t.setDaemon(true);
        this.readerThread = t;
        t.start();

        // 等认证结果：服务端在 auth_ok 之前不接受任何音频/任务帧
        try {
            if (!authLatch.await(AUTH_TIMEOUT_MS, TimeUnit.MILLISECONDS)) {
                throw new IOException("等待服务端认证响应超时");
            }
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw new IOException("认证被中断", e);
        }
        if (!authenticated) {
            throw new IOException("认证失败");
        }
    }

    /**
     * 开始一个识别任务。
     *
     * @return task id
     */
    public String startTask() throws IOException {
        if (!authenticated) {
            throw new IOException("尚未认证");
        }
        String taskId = V2Protocol.newTaskId();
        this.activeTaskId = taskId;
        this.sequencer.reset();
        sendText(V2Protocol.startFrame(taskId, config.language, config.context));
        return taskId;
    }

    /** 发送一段音频（f32le 字节）。seq 由内部递增。 */
    public void sendChunk(String taskId, byte[] float32Le) throws IOException {
        int seq = sequencer.nextChunkSeq();
        sendText(V2Protocol.chunkFrame(taskId, seq, float32Le));
    }

    /** 结束任务（seq 传「下一个」序号）。 */
    public void endTask(String taskId) throws IOException {
        sendText(V2Protocol.endFrame(taskId, sequencer.nextSeq()));
    }

    /** 取消任务。 */
    public void cancelTask(String taskId) throws IOException {
        sendText(V2Protocol.cancelFrame(taskId));
    }

    /** 关闭连接。 */
    public void close() {
        if (!closed.compareAndSet(false, true)) {
            return;
        }
        Socket s = socket;
        if (s != null) {
            try {
                s.close();
            } catch (IOException ignored) {
                // 关闭失败无需再报
            }
        }
        Thread t = readerThread;
        if (t != null) {
            t.interrupt();
        }
    }

    private void sendText(String text) throws IOException {
        OutputStream o = out;
        if (o == null || closed.get()) {
            throw new IOException("连接未建立或已关闭");
        }
        synchronized (this) {
            WebSocketCodec.writeFrame(o, WebSocketCodec.encodeText(text));
        }
    }

    private void readLoop() {
        StringBuilder fragment = new StringBuilder();
        int fragmentOpcode = -1;
        try {
            while (!closed.get()) {
                WebSocketCodec.Frame frame = WebSocketCodec.readFrame(in);
                switch (frame.opcode) {
                    case WebSocketCodec.OP_CLOSE:
                        return;
                    case WebSocketCodec.OP_PING:
                        synchronized (this) {
                            OutputStream o = out;
                            if (o != null && !closed.get()) {
                                WebSocketCodec.writeFrame(o, WebSocketCodec.encodePong(frame.payload));
                            }
                        }
                        break;
                    case WebSocketCodec.OP_PONG:
                        break;
                    case WebSocketCodec.OP_CONTINUATION:
                        fragment.append(frame.text());
                        if (frame.fin) {
                            dispatch(fragmentOpcode, fragment.toString());
                            fragment.setLength(0);
                            fragmentOpcode = -1;
                        }
                        break;
                    case WebSocketCodec.OP_TEXT:
                    case WebSocketCodec.OP_BINARY:
                        if (frame.fin) {
                            dispatch(frame.opcode, frame.text());
                        } else {
                            fragmentOpcode = frame.opcode;
                            fragment.setLength(0);
                            fragment.append(frame.text());
                        }
                        break;
                    default:
                        break;
                }
            }
        } catch (Exception e) {
            if (!closed.get()) {
                listener.onError("connection", "连接异常: " + e.getMessage());
            }
        } finally {
            authenticated = false;
            authLatch.countDown();
            if (!closed.get()) {
                closed.set(true);
                listener.onClosed();
            }
        }
    }

    private void dispatch(int opcode, String text) {
        if (text == null || text.isEmpty()) {
            return;
        }
        JSONObject o;
        try {
            o = new JSONObject(text);
        } catch (JSONException e) {
            listener.onError("bad_frame", "JSON 解析失败");
            return;
        }
        String type = V2Protocol.optString(o, "type");
        switch (type) {
            case "auth_ok": {
                V2Protocol.AuthOk ok = V2Protocol.parseAuthOk(o);
                String serverFp = ok.certSha256;
                // 服务端回报的指纹必须与配对时记录的一致（证书换了必须重新配对）
                if (serverFp != null && !serverFp.isEmpty()
                        && !CertPin.matches(config.certSha256, serverFp)) {
                    listener.onError("cert_changed", "服务端证书已变化，必须重新配对");
                    authLatch.countDown();
                    close();
                    return;
                }
                negotiatedCertSha256 = serverFp == null ? "" : serverFp;
                authenticated = true;
                authLatch.countDown();
                listener.onAuthenticated(negotiatedCertSha256);
                break;
            }
            case "start_ack": {
                V2Protocol.StartAck ack = V2Protocol.parseStartAck(o);
                listener.onStartAck(ack.id);
                break;
            }
            case "partial": {
                listener.onPartial(V2Protocol.parsePartial(o));
                break;
            }
            case "end_ack":
                break;
            case "final": {
                V2Protocol.FinalResult result = V2Protocol.parseFinal(o);
                listener.onFinal(result);
                break;
            }
            case "error": {
                V2Protocol.ErrorFrame err = V2Protocol.parseError(o);
                listener.onError(err.code, err.message);
                break;
            }
            default:
                listener.onError("bad_frame", "未知帧类型: " + type);
                break;
        }
    }
}
