package com.capswriter.tkm.ime.net;

import java.util.Base64;
import java.util.UUID;

import org.json.JSONException;
import org.json.JSONObject;

/**
 * LAN v2 协议的纯逻辑部分（消息构造/解析），与 PC 端
 * {@code core/server/connection/v2_asr.py} 严格对齐。
 *
 * 帧格式（JSON 文本帧）：
 * <pre>
 *   auth    {type, protocol, token}
 *   auth_ok {type, protocol, cert_sha256}
 *   start   {type, id(uuid), source:'mic', pcm:'f32le', sample_rate:16000, channels:1, language?, context?}
 *   chunk   {type, id, seq(从 1 递增), data(base64 f32le)}
 *   end     {type, id, seq(下一个 seq)}
 *   cancel  {type, id}
 * </pre>
 *
 * 服务端（PC 侧）对本客户端的硬约束：
 *  - 子协议必须是 {@code capswriter-asr.v2}，否则服务端以 4400 关闭；
 *  - 未认证（既没有 Authorization 头，也没有 auth 帧）不接受任何其它帧；
 *  - start 的 id 必须是可被 uuid.UUID() 解析的字符串；
 *  - chunk.seq 必须严格等于服务端的 seq_expected（从 1 递增，乱序即断链）；
 *  - end.seq 必须是「下一个」序号（N 个 chunk 之后为 N+1）。
 */
public final class V2Protocol {

    public static final String PROTOCOL = "capswriter-asr.v2";
    public static final String AUDIO_PCM = "f32le";
    public static final int AUDIO_RATE = 16000;
    public static final int AUDIO_CHANNELS = 1;
    public static final String SOURCE_MIC = "mic";
    public static final String DEFAULT_LANGUAGE = "auto";

    /** 服务端限制：language 最长 32 字符。 */
    public static final int MAX_LANGUAGE_LEN = 32;
    /** 服务端限制：context 最长 4096 字符。 */
    public static final int MAX_CONTEXT_LEN = 4096;

    private V2Protocol() {
    }

    /** 生成合法的 task id（服务端要求可被 uuid.UUID() 解析）。 */
    public static String newTaskId() {
        return UUID.randomUUID().toString();
    }

    /** auth 帧。 */
    public static String authFrame(String token) {
        JSONObject o = new JSONObject();
        try {
            o.put("type", "auth");
            o.put("protocol", PROTOCOL);
            o.put("token", token == null ? "" : token);
        } catch (JSONException e) {
            throw new IllegalStateException("构造 auth 帧失败", e);
        }
        return o.toString();
    }

    /** start 帧。 */
    public static String startFrame(String taskId, String language, String context) {
        JSONObject o = new JSONObject();
        try {
            o.put("type", "start");
            o.put("id", taskId);
            o.put("source", SOURCE_MIC);
            o.put("pcm", AUDIO_PCM);
            o.put("sample_rate", AUDIO_RATE);
            o.put("channels", AUDIO_CHANNELS);
            o.put("language", normalizeLanguage(language));
            String ctx = context == null ? "" : context;
            if (ctx.length() > MAX_CONTEXT_LEN) {
                ctx = ctx.substring(0, MAX_CONTEXT_LEN);
            }
            o.put("context", ctx);
        } catch (JSONException e) {
            throw new IllegalStateException("构造 start 帧失败", e);
        }
        return o.toString();
    }

    /** chunk 帧：data 是 f32le 字节的 base64。 */
    public static String chunkFrame(String taskId, int seq, byte[] float32Le) {
        JSONObject o = new JSONObject();
        try {
            o.put("type", "chunk");
            o.put("id", taskId);
            o.put("seq", seq);
            o.put("data", Base64.getEncoder().encodeToString(float32Le == null ? new byte[0] : float32Le));
        } catch (JSONException e) {
            throw new IllegalStateException("构造 chunk 帧失败", e);
        }
        return o.toString();
    }

    /** end 帧：seq 必须是「下一个」序号。 */
    public static String endFrame(String taskId, int nextSeq) {
        JSONObject o = new JSONObject();
        try {
            o.put("type", "end");
            o.put("id", taskId);
            o.put("seq", nextSeq);
        } catch (JSONException e) {
            throw new IllegalStateException("构造 end 帧失败", e);
        }
        return o.toString();
    }

    /** cancel 帧。 */
    public static String cancelFrame(String taskId) {
        JSONObject o = new JSONObject();
        try {
            o.put("type", "cancel");
            o.put("id", taskId);
        } catch (JSONException e) {
            throw new IllegalStateException("构造 cancel 帧失败", e);
        }
        return o.toString();
    }

    /** language 归一化：空 -> auto，超长截断。 */
    public static String normalizeLanguage(String language) {
        String lang = language == null ? "" : language.trim();
        if (lang.isEmpty()) {
            return DEFAULT_LANGUAGE;
        }
        if (lang.length() > MAX_LANGUAGE_LEN) {
            lang = lang.substring(0, MAX_LANGUAGE_LEN);
        }
        return lang;
    }

    // -- 服务端下行帧解析 --------------------------------------------------

    /** auth_ok：cert_sha256 为服务端证书指纹（可能为 null）。 */
    public static AuthOk parseAuthOk(JSONObject o) {
        return new AuthOk(optString(o, "protocol"), optString(o, "cert_sha256"));
    }

    /** start_ack。 */
    public static StartAck parseStartAck(JSONObject o) {
        return new StartAck(optString(o, "id"), optString(o, "protocol"),
                o.optJSONObject("engine"), o.optJSONObject("limits"));
    }

    /** partial（进度帧，无文本）。 */
    public static Partial parsePartial(JSONObject o) {
        return new Partial(optString(o, "id"), o.optInt("seq", 0),
                o.optLong("received_ms", 0L), o.optLong("received_bytes", 0L),
                o.optDouble("progress", 0.0));
    }

    /** final（终态，每 id 最多一帧）。 */
    public static FinalResult parseFinal(JSONObject o) {
        return new FinalResult(optString(o, "id"), optString(o, "status"),
                optString(o, "code"), optString(o, "text"), optString(o, "error"),
                o.optLong("duration_ms", 0L));
    }

    /** error 帧。 */
    public static ErrorFrame parseError(JSONObject o) {
        return new ErrorFrame(optString(o, "code"), optString(o, "message"), optString(o, "id"));
    }

    /** 取字符串字段；缺失或非字符串时返回空串（不抛异常）。 */
    public static String optString(JSONObject o, String key) {
        if (o == null || o.isNull(key)) {
            return "";
        }
        Object v = o.opt(key);
        return v instanceof String ? (String) v : String.valueOf(v);
    }

    /** auth_ok。 */
    public static final class AuthOk {
        public final String protocol;
        public final String certSha256;

        AuthOk(String protocol, String certSha256) {
            this.protocol = protocol;
            this.certSha256 = certSha256;
        }
    }

    /** start_ack。 */
    public static final class StartAck {
        public final String id;
        public final String protocol;
        public final JSONObject engine;
        public final JSONObject limits;

        StartAck(String id, String protocol, JSONObject engine, JSONObject limits) {
            this.id = id;
            this.protocol = protocol;
            this.engine = engine;
            this.limits = limits;
        }
    }

    /** partial 进度帧。 */
    public static final class Partial {
        public final String id;
        public final int seq;
        public final long receivedMs;
        public final long receivedBytes;
        public final double progress;

        Partial(String id, int seq, long receivedMs, long receivedBytes, double progress) {
            this.id = id;
            this.seq = seq;
            this.receivedMs = receivedMs;
            this.receivedBytes = receivedBytes;
            this.progress = progress;
        }
    }

    /** final 终态。 */
    public static final class FinalResult {
        public final String id;
        public final String status;
        public final String code;
        public final String text;
        public final String error;
        public final long durationMs;

        FinalResult(String id, String status, String code, String text, String error, long durationMs) {
            this.id = id;
            this.status = status;
            this.code = code;
            this.text = text;
            this.error = error;
            this.durationMs = durationMs;
        }

        /** 终态是否成功产出文本。 */
        public boolean isOk() {
            return "ok".equals(status) && text != null && !text.trim().isEmpty();
        }
    }

    /** error 帧。 */
    public static final class ErrorFrame {
        public final String code;
        public final String message;
        public final String id;

        ErrorFrame(String code, String message, String id) {
            this.code = code;
            this.message = message;
            this.id = id;
        }
    }
}
