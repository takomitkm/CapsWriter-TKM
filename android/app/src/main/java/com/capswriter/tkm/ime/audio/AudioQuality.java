package com.capswriter.tkm.ime.audio;

/**
 * 短/静音分类的纯逻辑部分（不依赖 Android 框架）。
 *
 * 状态名与 PC 端 schema.Result.status 保持一致：
 *  - no_input：没有有效音频输入（太短 / 空）；
 *  - no_speech：整段都是静音（数字静音）；
 *  - ok：有可用音频。
 *
 * 静音判定用「最大帧 RMS」而不是整段 RMS：
 * 30 秒里只有 1 秒人声时整段 RMS 会被静音稀释，误判成 no_speech；
 * 取 20ms 帧的最大 RMS 才等价于「这一段里有没有响动」。
 */
public final class AudioQuality {

    /** 低于该时长直接判 no_input（与服务端 MIN_AUDIO_SECONDS=0.1s 对齐）。 */
    public static final long MIN_DURATION_MS = 100L;

    /** 帧长（样本数，16kHz 下约 20ms）。 */
    public static final int FRAME_SAMPLES = 320;

    /** 静音阈值（RMS，归一化后）。约 -50dBFS。 */
    public static final float SILENCE_RMS = 0.003f;

    public static final String STATUS_OK = "ok";
    public static final String STATUS_NO_INPUT = "no_input";
    public static final String STATUS_NO_SPEECH = "no_speech";

    private AudioQuality() {
    }

    /**
     * 分类：先看时长，再看静音。
     *
     * @param durationMs 音频时长（毫秒）
     * @param samples    归一化后的样本（可为空）
     */
    public static String classify(long durationMs, float[] samples) {
        if (durationMs < MIN_DURATION_MS || samples == null || samples.length == 0) {
            return STATUS_NO_INPUT;
        }
        if (maxFrameRms(samples) < SILENCE_RMS) {
            return STATUS_NO_SPEECH;
        }
        return STATUS_OK;
    }

    /** 用已算出的最大帧 RMS 分类（录制过程中增量统计用）。 */
    public static String classifyByMaxFrameRms(long durationMs, float maxFrameRms) {
        if (durationMs < MIN_DURATION_MS) {
            return STATUS_NO_INPUT;
        }
        if (maxFrameRms < SILENCE_RMS) {
            return STATUS_NO_SPEECH;
        }
        return STATUS_OK;
    }

    /** 分帧后取最大的 RMS。 */
    public static float maxFrameRms(float[] samples) {
        if (samples == null || samples.length == 0) {
            return 0f;
        }
        float best = 0f;
        int frame = Math.max(1, FRAME_SAMPLES);
        for (int off = 0; off < samples.length; off += frame) {
            int end = Math.min(samples.length, off + frame);
            double sum = 0.0;
            for (int i = off; i < end; i++) {
                sum += (double) samples[i] * (double) samples[i];
            }
            double rms = Math.sqrt(sum / (end - off));
            if (rms > best) {
                best = (float) rms;
            }
        }
        return best;
    }
}
