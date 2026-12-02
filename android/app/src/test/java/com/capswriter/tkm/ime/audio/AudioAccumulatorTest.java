package com.capswriter.tkm.ime.audio;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

/**
 * 录音累积缓冲的确定性单测：统计口径、分类、以及并发安全。
 */
public class AudioAccumulatorTest {

    private static float[] constant(float value, int n) {
        float[] out = new float[n];
        java.util.Arrays.fill(out, value);
        return out;
    }

    @Test
    public void tracksSampleCountAndDuration() {
        AudioAccumulator a = new AudioAccumulator();
        a.append(constant(0.5f, 16000));
        assertEquals(16000, a.sampleCount());
        assertEquals(1000L, a.durationMs());
    }

    @Test
    public void accumulatesAudioBytes() {
        AudioAccumulator a = new AudioAccumulator();
        a.append(constant(0.5f, 1600));
        byte[] out = a.take();
        // f32le：4 字节一个样本
        assertEquals(1600 * 4, out.length);
        assertEquals(0.5f, PcmConverter.fromFloat32LeBytes(out)[0], 0f);
    }

    @Test
    public void takeClearsState() {
        AudioAccumulator a = new AudioAccumulator();
        a.append(constant(0.5f, 1600));
        a.take();
        assertEquals(0, a.sampleCount());
        assertEquals(0L, a.durationMs());
        assertEquals(0, a.take().length);
    }

    @Test
    public void classifiesSilenceAndSpeech() {
        AudioAccumulator silent = new AudioAccumulator();
        silent.append(constant(0f, 16000));
        assertEquals(AudioQuality.STATUS_NO_SPEECH, silent.classify());

        AudioAccumulator speech = new AudioAccumulator();
        speech.append(constant(0.3f, 16000));
        assertEquals(AudioQuality.STATUS_OK, speech.classify());

        AudioAccumulator tooShort = new AudioAccumulator();
        tooShort.append(constant(0.3f, 100));
        assertEquals(AudioQuality.STATUS_NO_INPUT, tooShort.classify());
    }

    @Test
    public void maxFrameRmsSeesSpeechInLongSilence() {
        AudioAccumulator a = new AudioAccumulator();
        a.append(constant(0f, 32000));
        a.append(constant(0.2f, 3200));
        assertTrue(a.maxFrameRms() > AudioQuality.SILENCE_RMS);
        assertEquals(AudioQuality.STATUS_OK, a.classify());
    }

    @Test
    public void concurrentAppendIsSafe() throws Exception {
        // 采集线程写、主线程读的场景：并发 append 不应丢样本或抛异常
        final AudioAccumulator a = new AudioAccumulator();
        final int writers = 4;
        final int chunks = 500;
        final CountDownLatch done = new CountDownLatch(writers);
        for (int w = 0; w < writers; w++) {
            new Thread(() -> {
                try {
                    for (int i = 0; i < chunks; i++) {
                        a.append(constant(0.1f, 160));
                    }
                } finally {
                    done.countDown();
                }
            }).start();
        }
        assertTrue(done.await(30, TimeUnit.SECONDS));
        assertEquals(writers * chunks * 160, a.sampleCount());
    }
}
