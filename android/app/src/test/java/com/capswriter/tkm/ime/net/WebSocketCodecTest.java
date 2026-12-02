package com.capswriter.tkm.ime.net;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;

/**
 * WebSocket 编解码与握手的确定性单测。
 */
public class WebSocketCodecTest {

    @Test
    public void acceptMatchesRfc6455Example() {
        // RFC 6455 §1.3 的示例
        assertEquals("s3pPLMBiTxaQ9kYGzzhZRbK+xOo=",
                WebSocketCodec.computeAccept("dGhlIHNhbXBsZSBub25jZQ=="));
    }

    @Test
    public void keyIsSixteenRandomBytes() {
        String key = WebSocketCodec.newKey();
        assertEquals(24, key.length());   // base64(16 bytes)
    }

    @Test
    public void textFrameRoundTrip() throws IOException {
        String payload = "{\"type\":\"auth\",\"protocol\":\"capswriter-asr.v2\"}";
        byte[] frame = WebSocketCodec.encodeText(payload);
        WebSocketCodec.Frame decoded = WebSocketCodec.readFrame(new ByteArrayInputStream(frame));
        assertTrue(decoded.fin);
        assertEquals(WebSocketCodec.OP_TEXT, decoded.opcode);
        assertEquals(payload, decoded.text());
    }

    @Test
    public void clientFramesAreMasked() {
        byte[] frame = WebSocketCodec.encodeText("hello");
        // 第 2 字节的 mask 位必须置上
        assertEquals((byte) 0x80, (byte) (frame[1] & 0x80));
    }

    @Test
    public void maskedFrameIsUnmaskedOnRead() throws IOException {
        byte[] frame = WebSocketCodec.encodeText("hello");
        WebSocketCodec.Frame decoded = WebSocketCodec.readFrame(new ByteArrayInputStream(frame));
        assertEquals("hello", decoded.text());
    }

    @Test
    public void unmaskedServerFrameIsReadCorrectly() throws IOException {
        // 服务端不掩码：手动构造一帧
        byte[] payload = "hi".getBytes(StandardCharsets.UTF_8);
        byte[] frame = new byte[2 + payload.length];
        frame[0] = (byte) 0x81;
        frame[1] = (byte) payload.length;
        System.arraycopy(payload, 0, frame, 2, payload.length);
        WebSocketCodec.Frame decoded = WebSocketCodec.readFrame(new ByteArrayInputStream(frame));
        assertEquals("hi", decoded.text());
    }

    @Test
    public void largeFrameUsesExtendedLength() throws IOException {
        String big = new String(new char[70000]).replace('\0', 'x');
        byte[] frame = WebSocketCodec.encodeText(big);
        // 70000 > 65535 -> 8 字节扩展长度
        assertEquals((byte) 127, (byte) (frame[1] & 0x7F));
        WebSocketCodec.Frame decoded = WebSocketCodec.readFrame(new ByteArrayInputStream(frame));
        assertEquals(big.length(), decoded.payload.length);
    }

    @Test
    public void mediumFrameUsesTwoByteLength() throws IOException {
        String mid = new String(new char[1000]).replace('\0', 'y');
        byte[] frame = WebSocketCodec.encodeText(mid);
        assertEquals((byte) 126, (byte) (frame[1] & 0x7F));
        WebSocketCodec.Frame decoded = WebSocketCodec.readFrame(new ByteArrayInputStream(frame));
        assertEquals(mid.length(), decoded.payload.length);
    }

    @Test
    public void closeFrameCarriesCode() throws IOException {
        byte[] frame = WebSocketCodec.encodeClose(1000, "bye");
        WebSocketCodec.Frame decoded = WebSocketCodec.readFrame(new ByteArrayInputStream(frame));
        assertEquals(WebSocketCodec.OP_CLOSE, decoded.opcode);
        assertEquals(1000, ((decoded.payload[0] & 0xFF) << 8) | (decoded.payload[1] & 0xFF));
    }

    @Test
    public void handshakeRequestContainsSubprotocol() {
        String key = WebSocketCodec.newKey();
        String req = WsHandshake.buildRequest("192.168.1.10", 6017, "/", key, V2Protocol.PROTOCOL);
        assertTrue(req.startsWith("GET / HTTP/1.1\r\n"));
        assertTrue(req.contains("Host: 192.168.1.10:6017\r\n"));
        assertTrue(req.contains("Upgrade: websocket\r\n"));
        assertTrue(req.contains("Connection: Upgrade\r\n"));
        assertTrue(req.contains("Sec-WebSocket-Key: " + key + "\r\n"));
        assertTrue(req.contains("Sec-WebSocket-Version: 13\r\n"));
        assertTrue(req.contains("Sec-WebSocket-Protocol: capswriter-asr.v2\r\n"));
        assertTrue(req.endsWith("\r\n\r\n"));
    }

    @Test
    public void handshakeResponseIsParsed() throws IOException {
        String key = "dGhlIHNhbXBsZSBub25jZQ==";
        String raw = "HTTP/1.1 101 Switching Protocols\r\n"
                + "Upgrade: websocket\r\n"
                + "Connection: Upgrade\r\n"
                + "Sec-WebSocket-Accept: " + WebSocketCodec.computeAccept(key) + "\r\n"
                + "Sec-WebSocket-Protocol: capswriter-asr.v2\r\n"
                + "\r\n";
        WsHandshake.Response resp = WsHandshake.readResponse(
                new ByteArrayInputStream(raw.getBytes(StandardCharsets.ISO_8859_1)));
        assertEquals(101, resp.code);
        assertEquals("websocket", resp.header("upgrade"));
        assertEquals("capswriter-asr.v2", resp.header("sec-websocket-protocol"));
        WsHandshake.verify(resp, key, V2Protocol.PROTOCOL);
    }

    @Test(expected = IOException.class)
    public void handshakeRejectsWrongAccept() throws IOException {
        String raw = "HTTP/1.1 101 Switching Protocols\r\n"
                + "Upgrade: websocket\r\n"
                + "Connection: Upgrade\r\n"
                + "Sec-WebSocket-Accept: wrong\r\n\r\n";
        WsHandshake.Response resp = WsHandshake.readResponse(
                new ByteArrayInputStream(raw.getBytes(StandardCharsets.ISO_8859_1)));
        WsHandshake.verify(resp, "dGhlIHNhbXBsZSBub25jZQ==", V2Protocol.PROTOCOL);
    }

    @Test(expected = IOException.class)
    public void handshakeRejectsNon101() throws IOException {
        String raw = "HTTP/1.1 403 Forbidden\r\n\r\n";
        WsHandshake.Response resp = WsHandshake.readResponse(
                new ByteArrayInputStream(raw.getBytes(StandardCharsets.ISO_8859_1)));
        WsHandshake.verify(resp, "k", V2Protocol.PROTOCOL);
    }

    @Test(expected = IOException.class)
    public void handshakeRejectsWrongSubprotocol() throws IOException {
        String key = "dGhlIHNhbXBsZSBub25jZQ==";
        String raw = "HTTP/1.1 101 Switching Protocols\r\n"
                + "Upgrade: websocket\r\n"
                + "Connection: Upgrade\r\n"
                + "Sec-WebSocket-Accept: " + WebSocketCodec.computeAccept(key) + "\r\n"
                + "Sec-WebSocket-Protocol: other.proto\r\n\r\n";
        WsHandshake.Response resp = WsHandshake.readResponse(
                new ByteArrayInputStream(raw.getBytes(StandardCharsets.ISO_8859_1)));
        WsHandshake.verify(resp, key, V2Protocol.PROTOCOL);
    }

    @Test
    public void handshakeResponseDoesNotOverreadFrames() throws IOException {
        // 响应头后紧跟一帧数据：读响应不能把帧内容吃掉
        String key = "dGhlIHNhbXBsZSBub25jZQ==";
        String raw = "HTTP/1.1 101 Switching Protocols\r\n"
                + "Upgrade: websocket\r\n"
                + "Connection: Upgrade\r\n"
                + "Sec-WebSocket-Accept: " + WebSocketCodec.computeAccept(key) + "\r\n\r\n";
        byte[] head = raw.getBytes(StandardCharsets.ISO_8859_1);
        byte[] frame = WebSocketCodec.encodeText("after");
        byte[] all = new byte[head.length + frame.length];
        System.arraycopy(head, 0, all, 0, head.length);
        System.arraycopy(frame, 0, all, head.length, frame.length);

        java.io.ByteArrayInputStream in = new java.io.ByteArrayInputStream(all);
        WsHandshake.readResponse(in);
        WebSocketCodec.Frame decoded = WebSocketCodec.readFrame(in);
        assertEquals("after", decoded.text());
    }

    @Test
    public void fingerprintNormalizeMatchesServerRules() {
        assertEquals("aabbcc", CertPin.normalize("sha256:AA:BB:CC"));
        assertEquals("aabbcc", CertPin.normalize("AABBCC"));
        assertEquals("aabbcc", CertPin.normalize("aa:bb:cc"));
        assertEquals("", CertPin.normalize(null));
    }

    @Test
    public void fingerprintMatchIsCaseAndFormatInsensitive() {
        assertTrue(CertPin.matches("sha256:AA:BB", "aabb"));
        assertFalse(CertPin.matches("aabb", "aabc"));
        assertFalse(CertPin.matches("", "aabb"));
    }
}
