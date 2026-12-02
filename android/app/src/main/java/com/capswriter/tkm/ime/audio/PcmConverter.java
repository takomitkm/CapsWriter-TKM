package com.capswriter.tkm.ime.audio;

/**
 * PCM 格式转换的纯逻辑部分（不依赖 Android 框架），便于 JVM 单测。
 *
 * 约定（与 PC 端 LAN v2 协议一致）：
 *  - 采集格式：PCM16LE、单声道（AudioRecord 原始输出）；
 *  - 归一化：sample / 32768f -> [-1.0, 1.0)；
 *  - 线上格式：Float32LE（4 字节小端），base64 后放入 chunk.data；
 *  - 服务端按 np.frombuffer(data, dtype=np.float32) 解码，故字节序必须是小端。
 */
public final class PcmConverter {

    /** int16 满量程对应的归一化除数（32768 -> 1.0，-32768 -> -1.0）。 */
    public static final float INT16_SCALE = 32768f;

    private PcmConverter() {
    }

    /** PCM16 -> 归一化 float（sample / 32768f）。 */
    public static float[] toFloat(short[] pcm) {
        if (pcm == null || pcm.length == 0) {
            return new float[0];
        }
        float[] out = new float[pcm.length];
        for (int i = 0; i < pcm.length; i++) {
            out[i] = pcm[i] / INT16_SCALE;
        }
        return out;
    }

    /** 归一化 float -> Float32LE 字节（4 字节小端）。 */
    public static byte[] toFloat32LeBytes(float[] samples) {
        if (samples == null || samples.length == 0) {
            return new byte[0];
        }
        byte[] out = new byte[samples.length * 4];
        int o = 0;
        for (float v : samples) {
            int bits = Float.floatToIntBits(v);
            out[o++] = (byte) (bits & 0xFF);
            out[o++] = (byte) ((bits >>> 8) & 0xFF);
            out[o++] = (byte) ((bits >>> 16) & 0xFF);
            out[o++] = (byte) ((bits >>> 24) & 0xFF);
        }
        return out;
    }

    /** Float32LE 字节 -> float 数组（与 toFloat32LeBytes 互逆）。 */
    public static float[] fromFloat32LeBytes(byte[] bytes) {
        if (bytes == null || bytes.length == 0) {
            return new float[0];
        }
        if (bytes.length % 4 != 0) {
            throw new IllegalArgumentException("Float32LE 长度必须是 4 的倍数: " + bytes.length);
        }
        int n = bytes.length / 4;
        float[] out = new float[n];
        for (int i = 0; i < n; i++) {
            int o = i * 4;
            int bits = (bytes[o] & 0xFF)
                    | ((bytes[o + 1] & 0xFF) << 8)
                    | ((bytes[o + 2] & 0xFF) << 16)
                    | ((bytes[o + 3] & 0xFF) << 24);
            out[i] = Float.intBitsToFloat(bits);
        }
        return out;
    }

    /** 整体 RMS（用于静音判定）。 */
    public static double rms(float[] samples) {
        if (samples == null || samples.length == 0) {
            return 0.0;
        }
        double sum = 0.0;
        for (float v : samples) {
            sum += (double) v * (double) v;
        }
        return Math.sqrt(sum / samples.length);
    }
}
