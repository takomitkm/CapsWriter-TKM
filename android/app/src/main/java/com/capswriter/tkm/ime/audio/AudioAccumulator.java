package com.capswriter.tkm.ime.audio;

import java.io.ByteArrayOutputStream;

/**
 * 录音累积缓冲（纯逻辑 + 线程安全，不依赖 Android 框架）。
 *
 * 为什么单独一个类：采集回调跑在麦克风线程上，而「松手 -> 取音频 -> 送识别」
 * 跑在主线程上，两者会同时碰这块缓冲。做成同步方法即可消除竞态，
 * 不用把整条录音链都挪到主线程（那样会掉帧）。
 *
 * 音频只存在内存里（{@link ByteArrayOutputStream}），不落盘、不写共享目录。
 */
public final class AudioAccumulator {

    private final ByteArrayOutputStream buffer = new ByteArrayOutputStream();
    private int samples;
    private float maxFrameRms;
    private long durationMs;

    /** 追加一段归一化 float（16kHz 单声道）。 */
    public synchronized void append(float[] pcm) {
        if (pcm == null || pcm.length == 0) {
            return;
        }
        byte[] le = PcmConverter.toFloat32LeBytes(pcm);
        buffer.write(le, 0, le.length);
        samples += pcm.length;
        durationMs = samples * 1000L / 16000L;
        float rms = AudioQuality.maxFrameRms(pcm);
        if (rms > maxFrameRms) {
            maxFrameRms = rms;
        }
    }

    /** 已累积的样本数。 */
    public synchronized int sampleCount() {
        return samples;
    }

    /** 已累积时长（毫秒）。 */
    public synchronized long durationMs() {
        return durationMs;
    }

    /** 最大帧 RMS（静音判定用）。 */
    public synchronized float maxFrameRms() {
        return maxFrameRms;
    }

    /** 取走音频（f32le 字节）并清空。 */
    public synchronized byte[] take() {
        byte[] out = buffer.toByteArray();
        buffer.reset();
        samples = 0;
        maxFrameRms = 0f;
        durationMs = 0L;
        return out;
    }

    /** 只清空，不取。 */
    public synchronized void clear() {
        buffer.reset();
        samples = 0;
        maxFrameRms = 0f;
        durationMs = 0L;
    }

    /** 按累积到的时长与最大帧 RMS 分类（ok / no_input / no_speech）。 */
    public synchronized String classify() {
        return AudioQuality.classifyByMaxFrameRms(durationMs, maxFrameRms);
    }
}
