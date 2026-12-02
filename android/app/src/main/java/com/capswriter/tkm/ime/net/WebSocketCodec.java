package com.capswriter.tkm.ime.net;

import java.io.EOFException;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.security.SecureRandom;
import java.util.Base64;

/**
 * 最小 WebSocket（RFC 6455）编解码的纯逻辑部分，便于 JVM 单测。
 *
 * 只实现 v2 协议需要的部分：
 *  - 客户端发出的帧必须掩码（masked），服务端发出的帧不掩码；
 *  - 支持文本帧、二进制帧、分片（continuation）、ping/pong、close；
 *  - 不实现压缩扩展（permessage-deflate）。
 */
public final class WebSocketCodec {

    /** RFC 6455 规定的握手 GUID。 */
    public static final String MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";

    public static final int OP_CONTINUATION = 0x0;
    public static final int OP_TEXT = 0x1;
    public static final int OP_BINARY = 0x2;
    public static final int OP_CLOSE = 0x8;
    public static final int OP_PING = 0x9;
    public static final int OP_PONG = 0xA;

    private static final SecureRandom RANDOM = new SecureRandom();

    private WebSocketCodec() {
    }

    /** 计算握手应答头 Sec-WebSocket-Accept。 */
    public static String computeAccept(String secWebSocketKey) {
        try {
            MessageDigest sha1 = MessageDigest.getInstance("SHA-1");
            byte[] digest = sha1.digest((secWebSocketKey + MAGIC).getBytes(StandardCharsets.US_ASCII));
            return Base64.getEncoder().encodeToString(digest);
        } catch (NoSuchAlgorithmException e) {
            throw new IllegalStateException("SHA-1 不可用", e);
        }
    }

    /** 生成 16 字节随机 key（握手用）。 */
    public static String newKey() {
        byte[] raw = new byte[16];
        RANDOM.nextBytes(raw);
        return Base64.getEncoder().encodeToString(raw);
    }

    /** 构造客户端文本帧（已掩码）。 */
    public static byte[] encodeText(String payload) {
        return encode(OP_TEXT, payload.getBytes(StandardCharsets.UTF_8));
    }

    /** 构造客户端 ping 帧（已掩码）。 */
    public static byte[] encodePing(byte[] payload) {
        return encode(OP_PING, payload == null ? new byte[0] : payload);
    }

    /** 构造客户端 pong 帧（已掩码）。 */
    public static byte[] encodePong(byte[] payload) {
        return encode(OP_PONG, payload == null ? new byte[0] : payload);
    }

    /** 构造客户端 close 帧（已掩码），带状态码。 */
    public static byte[] encodeClose(int code, String reason) {
        byte[] reasonBytes = reason == null ? new byte[0] : reason.getBytes(StandardCharsets.UTF_8);
        byte[] payload = new byte[2 + reasonBytes.length];
        payload[0] = (byte) ((code >> 8) & 0xFF);
        payload[1] = (byte) (code & 0xFF);
        System.arraycopy(reasonBytes, 0, payload, 2, reasonBytes.length);
        return encode(OP_CLOSE, payload);
    }

    private static byte[] encode(int opcode, byte[] payload) {
        int len = payload.length;
        int headerLen = 2;
        if (len > 0xFFFF) {
            headerLen += 8;
        } else if (len > 125) {
            headerLen += 2;
        }
        byte[] frame = new byte[headerLen + 4 + len];
        frame[0] = (byte) (0x80 | (opcode & 0x0F));       // FIN + opcode
        int offset = 2;
        if (len > 0xFFFF) {
            frame[1] = (byte) (0x80 | 127);
            long l = len;
            for (int i = 0; i < 8; i++) {
                frame[2 + i] = (byte) (l >> (8 * (7 - i)));
            }
            offset = 10;
        } else if (len > 125) {
            frame[1] = (byte) (0x80 | 126);
            frame[2] = (byte) ((len >> 8) & 0xFF);
            frame[3] = (byte) (len & 0xFF);
            offset = 4;
        } else {
            frame[1] = (byte) (0x80 | len);
        }
        byte[] mask = new byte[4];
        RANDOM.nextBytes(mask);
        System.arraycopy(mask, 0, frame, offset, 4);
        offset += 4;
        for (int i = 0; i < len; i++) {
            frame[offset + i] = (byte) (payload[i] ^ mask[i % 4]);
        }
        return frame;
    }

    /** 写出一整帧。 */
    public static void writeFrame(OutputStream out, byte[] frame) throws IOException {
        out.write(frame);
        out.flush();
    }

    /** 读取一帧（阻塞）。 */
    public static Frame readFrame(InputStream in) throws IOException {
        int b0 = in.read();
        if (b0 < 0) {
            throw new EOFException("连接已关闭");
        }
        int b1 = in.read();
        if (b1 < 0) {
            throw new EOFException("连接已关闭");
        }
        boolean fin = (b0 & 0x80) != 0;
        int opcode = b0 & 0x0F;
        boolean masked = (b1 & 0x80) != 0;
        long len = b1 & 0x7F;
        if (len == 126) {
            len = ((long) readByte(in) << 8) | readByte(in);
        } else if (len == 127) {
            len = 0;
            for (int i = 0; i < 8; i++) {
                len = (len << 8) | readByte(in);
            }
        }
        byte[] mask = null;
        if (masked) {
            mask = new byte[4];
            readFully(in, mask);
        }
        if (len > Integer.MAX_VALUE) {
            throw new IOException("帧过大: " + len);
        }
        byte[] payload = new byte[(int) len];
        readFully(in, payload);
        if (mask != null) {
            for (int i = 0; i < payload.length; i++) {
                payload[i] = (byte) (payload[i] ^ mask[i % 4]);
            }
        }
        return new Frame(fin, opcode, payload);
    }

    private static int readByte(InputStream in) throws IOException {
        int b = in.read();
        if (b < 0) {
            throw new EOFException("连接已关闭");
        }
        return b;
    }

    private static void readFully(InputStream in, byte[] buf) throws IOException {
        int off = 0;
        while (off < buf.length) {
            int n = in.read(buf, off, buf.length - off);
            if (n < 0) {
                throw new EOFException("连接已关闭");
            }
            off += n;
        }
    }

    /** 一帧 WebSocket 数据。 */
    public static final class Frame {
        public final boolean fin;
        public final int opcode;
        public final byte[] payload;

        public Frame(boolean fin, int opcode, byte[] payload) {
            this.fin = fin;
            this.opcode = opcode;
            this.payload = payload;
        }

        public String text() {
            return new String(payload, StandardCharsets.UTF_8);
        }
    }
}
