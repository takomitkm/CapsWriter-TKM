package com.capswriter.tkm.ime.net;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import org.json.JSONObject;
import org.junit.Test;

import java.util.Base64;

/**
 * v2 协议帧的确定性单测：字段名与取值必须与服务端 v2_asr.py 完全一致。
 *
 * 服务端会拒绝以下任何一项，测试就是把这些约束钉死：
 *  - start.pcm 必须是 'f32le'、sample_rate 必须是 16000、channels 必须是 1；
 *  - start.source 必须是 'mic'；
 *  - chunk.data 必须能 base64 解码，且长度是 4 的倍数（f32le 对齐）；
 *  - chunk.seq 必须从 1 严格递增；
 *  - end.seq 必须是下一个序号。
 */
public class V2ProtocolTest {

    @Test
    public void constantsMatchServer() {
        assertEquals("capswriter-asr.v2", V2Protocol.PROTOCOL);
        assertEquals("f32le", V2Protocol.AUDIO_PCM);
        assertEquals(16000, V2Protocol.AUDIO_RATE);
        assertEquals(1, V2Protocol.AUDIO_CHANNELS);
        assertEquals("mic", V2Protocol.SOURCE_MIC);
    }

    @Test
    public void authFrameShape() throws Exception {
        JSONObject o = new JSONObject(V2Protocol.authFrame("secret-token"));
        assertEquals("auth", o.getString("type"));
        assertEquals("capswriter-asr.v2", o.getString("protocol"));
        assertEquals("secret-token", o.getString("token"));
    }

    @Test
    public void startFrameShape() throws Exception {
        String id = V2Protocol.newTaskId();
        JSONObject o = new JSONObject(V2Protocol.startFrame(id, "zh", "ctx"));
        assertEquals("start", o.getString("type"));
        assertEquals(id, o.getString("id"));
        assertEquals("mic", o.getString("source"));
        assertEquals("f32le", o.getString("pcm"));
        assertEquals(16000, o.getInt("sample_rate"));
        assertEquals(1, o.getInt("channels"));
        assertEquals("zh", o.getString("language"));
        assertEquals("ctx", o.getString("context"));
    }

    @Test
    public void startFrameDefaultsLanguageToAuto() throws Exception {
        JSONObject o = new JSONObject(V2Protocol.startFrame(V2Protocol.newTaskId(), "", ""));
        assertEquals("auto", o.getString("language"));
        assertEquals("", o.getString("context"));
    }

    @Test
    public void startFrameTruncatesOverlongLanguage() throws Exception {
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < 100; i++) {
            sb.append('a');
        }
        JSONObject o = new JSONObject(V2Protocol.startFrame(V2Protocol.newTaskId(), sb.toString(), ""));
        assertEquals(32, o.getString("language").length());
    }

    @Test
    public void chunkFrameShapeAndBase64() throws Exception {
        byte[] audio = new byte[]{0, 0, (byte) 0x80, 0x3F};   // 1.0f 小端
        JSONObject o = new JSONObject(V2Protocol.chunkFrame("tid", 1, audio));
        assertEquals("chunk", o.getString("type"));
        assertEquals("tid", o.getString("id"));
        assertEquals(1, o.getInt("seq"));
        byte[] decoded = Base64.getDecoder().decode(o.getString("data"));
        assertEquals(4, decoded.length);
        assertEquals(0, decoded[0]);
        assertEquals(0x3F, decoded[3]);
    }

    @Test
    public void chunkDataLengthIsFourByteAligned() throws Exception {
        // 服务端要求 len(data) % 4 == 0
        for (int samples : new int[]{1, 2, 100, 16000}) {
            byte[] audio = new byte[samples * 4];
            JSONObject o = new JSONObject(V2Protocol.chunkFrame("tid", 1, audio));
            byte[] decoded = Base64.getDecoder().decode(o.getString("data"));
            assertEquals(0, decoded.length % 4);
        }
    }

    @Test
    public void endFrameCarriesNextSeq() throws Exception {
        JSONObject o = new JSONObject(V2Protocol.endFrame("tid", 4));
        assertEquals("end", o.getString("type"));
        assertEquals("tid", o.getString("id"));
        assertEquals(4, o.getInt("seq"));
    }

    @Test
    public void cancelFrameShape() throws Exception {
        JSONObject o = new JSONObject(V2Protocol.cancelFrame("tid"));
        assertEquals("cancel", o.getString("type"));
        assertEquals("tid", o.getString("id"));
    }

    @Test
    public void parseFinalFrame() throws Exception {
        JSONObject o = new JSONObject();
        o.put("type", "final");
        o.put("id", "tid");
        o.put("status", "ok");
        o.put("code", "");
        o.put("text", "你好世界");
        o.put("error", "");
        o.put("duration_ms", 1234);
        V2Protocol.FinalResult r = V2Protocol.parseFinal(o);
        assertEquals("tid", r.id);
        assertEquals("ok", r.status);
        assertEquals("你好世界", r.text);
        assertEquals(1234L, r.durationMs);
        assertTrue(r.isOk());
    }

    @Test
    public void parseFinalWithoutTextIsNotOk() throws Exception {
        JSONObject o = new JSONObject();
        o.put("type", "final");
        o.put("id", "tid");
        o.put("status", "no_speech");
        o.put("text", "");
        V2Protocol.FinalResult r = V2Protocol.parseFinal(o);
        assertFalse(r.isOk());
        assertEquals("no_speech", r.status);
    }

    @Test
    public void parsePartialFrame() throws Exception {
        JSONObject o = new JSONObject();
        o.put("type", "partial");
        o.put("id", "tid");
        o.put("seq", 3);
        o.put("received_ms", 500);
        o.put("received_bytes", 32000);
        o.put("progress", 0.25);
        V2Protocol.Partial p = V2Protocol.parsePartial(o);
        assertEquals(3, p.seq);
        assertEquals(500L, p.receivedMs);
        assertEquals(0.25, p.progress, 1e-9);
    }

    @Test
    public void parseAuthOkKeepsCertFingerprint() throws Exception {
        JSONObject o = new JSONObject();
        o.put("type", "auth_ok");
        o.put("protocol", "capswriter-asr.v2");
        o.put("cert_sha256", "ab12");
        V2Protocol.AuthOk ok = V2Protocol.parseAuthOk(o);
        assertEquals("capswriter-asr.v2", ok.protocol);
        assertEquals("ab12", ok.certSha256);
    }

    @Test
    public void parseErrorFrame() throws Exception {
        JSONObject o = new JSONObject();
        o.put("type", "error");
        o.put("code", "bad_seq");
        o.put("message", "seq 乱序");
        V2Protocol.ErrorFrame e = V2Protocol.parseError(o);
        assertEquals("bad_seq", e.code);
        assertEquals("seq 乱序", e.message);
    }

    @Test
    public void optStringToleratesMissingAndNull() throws Exception {
        JSONObject o = new JSONObject();
        o.put("a", "x");
        o.put("b", JSONObject.NULL);
        assertEquals("x", V2Protocol.optString(o, "a"));
        assertEquals("", V2Protocol.optString(o, "b"));
        assertEquals("", V2Protocol.optString(o, "missing"));
    }
}
