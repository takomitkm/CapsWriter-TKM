package com.capswriter.tkm.ime.net;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.util.LinkedHashMap;
import java.util.Map;

/**
 * WebSocket 握手（HTTP/1.1 Upgrade）的纯逻辑部分，便于 JVM 单测。
 *
 * 请求必须带 {@code Sec-WebSocket-Protocol: capswriter-asr.v2}：
 * PC 端 {@code v2_asr.py} 用 {@code websockets.serve(subprotocols=[PROTOCOL])} 起服务，
 * 子协议不匹配会被服务端以 4400 直接关掉。
 */
public final class WsHandshake {

    /** 握手响应的最大字节数（防御畸形响应）。 */
    public static final int MAX_HEADER_BYTES = 16 * 1024;

    private WsHandshake() {
    }

    /** 构造客户端握手请求。 */
    public static String buildRequest(String host, int port, String path, String key, String subprotocol) {
        String target = (path == null || path.isEmpty()) ? "/" : path;
        StringBuilder sb = new StringBuilder();
        sb.append("GET ").append(target).append(" HTTP/1.1\r\n");
        sb.append("Host: ").append(host).append(':').append(port).append("\r\n");
        sb.append("Upgrade: websocket\r\n");
        sb.append("Connection: Upgrade\r\n");
        sb.append("Sec-WebSocket-Key: ").append(key).append("\r\n");
        sb.append("Sec-WebSocket-Version: 13\r\n");
        if (subprotocol != null && !subprotocol.isEmpty()) {
            sb.append("Sec-WebSocket-Protocol: ").append(subprotocol).append("\r\n");
        }
        sb.append("\r\n");
        return sb.toString();
    }

    /**
     * 读取并解析握手响应（读到空行为止，不多读一个字节）。
     *
     * @return 状态码与响应头
     */
    public static Response readResponse(InputStream in) throws IOException {
        ByteArrayOutputStream buf = new ByteArrayOutputStream();
        while (true) {
            int b = in.read();
            if (b < 0) {
                throw new IOException("握手期间连接被关闭");
            }
            buf.write(b);
            if (buf.size() > MAX_HEADER_BYTES) {
                throw new IOException("握手响应头过大");
            }
            // 结束标记是 "\r\n\r\n"：检查已读字节的末尾 4 个
            int size = buf.size();
            if (size >= 4) {
                byte[] tail = buf.toByteArray();
                int from = size - 4;
                if (tail[from] == '\r' && tail[from + 1] == '\n'
                        && tail[from + 2] == '\r' && tail[from + 3] == '\n') {
                    return parse(tail);
                }
            }
        }
    }

    /** 解析握手响应字节。 */
    public static Response parse(byte[] raw) throws IOException {
        String text = new String(raw, StandardCharsets.ISO_8859_1);
        String[] lines = text.split("\r\n");
        if (lines.length == 0) {
            throw new IOException("空的握手响应");
        }
        String statusLine = lines[0];
        int sp1 = statusLine.indexOf(' ');
        int sp2 = sp1 < 0 ? -1 : statusLine.indexOf(' ', sp1 + 1);
        if (sp1 < 0 || sp2 < 0) {
            throw new IOException("非法状态行: " + statusLine);
        }
        int code;
        try {
            code = Integer.parseInt(statusLine.substring(sp1 + 1, sp2).trim());
        } catch (NumberFormatException e) {
            throw new IOException("非法状态码: " + statusLine);
        }
        Map<String, String> headers = new LinkedHashMap<>();
        for (int i = 1; i < lines.length; i++) {
            String line = lines[i];
            if (line.isEmpty()) {
                break;
            }
            int colon = line.indexOf(':');
            if (colon <= 0) {
                continue;
            }
            headers.put(line.substring(0, colon).trim().toLowerCase(),
                    line.substring(colon + 1).trim());
        }
        return new Response(code, headers);
    }

    /**
     * 校验握手响应。
     *
     * @param expectProtocol 服务端应当回显的子协议（可空表示不校验）
     */
    public static void verify(Response response, String key, String expectProtocol) throws IOException {
        if (response.code != 101) {
            throw new IOException("握手失败，HTTP 状态码 " + response.code);
        }
        String upgrade = response.header("upgrade");
        if (upgrade == null || !upgrade.toLowerCase().contains("websocket")) {
            throw new IOException("握手失败，缺少 Upgrade: websocket");
        }
        String connection = response.header("connection");
        if (connection == null || !connection.toLowerCase().contains("upgrade")) {
            throw new IOException("握手失败，缺少 Connection: Upgrade");
        }
        String accept = response.header("sec-websocket-accept");
        String expected = WebSocketCodec.computeAccept(key);
        if (accept == null || !accept.trim().equals(expected)) {
            throw new IOException("握手失败，Sec-WebSocket-Accept 不匹配");
        }
        if (expectProtocol != null && !expectProtocol.isEmpty()) {
            String proto = response.header("sec-websocket-protocol");
            if (proto == null || !proto.trim().equals(expectProtocol)) {
                throw new IOException("握手失败，子协议不匹配，期望 " + expectProtocol + " 实际 " + proto);
            }
        }
    }

    /** 握手响应。 */
    public static final class Response {
        public final int code;
        public final Map<String, String> headers;

        Response(int code, Map<String, String> headers) {
            this.code = code;
            this.headers = headers;
        }

        /** 取响应头（大小写不敏感）。 */
        public String header(String name) {
            return headers.get(name.toLowerCase());
        }
    }
}
