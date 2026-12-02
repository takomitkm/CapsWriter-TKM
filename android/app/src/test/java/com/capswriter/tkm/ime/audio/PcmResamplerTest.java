package com.capswriter.tkm.ime.audio;

import static org.junit.Assert.assertArrayEquals;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

/**
 * 重采样的确定性单测：覆盖「有状态」「比例」「抗混叠」「直通」四条性质。
 * 这些用例在 JVM 上跑，不依赖真机，可进 CI。
 */
public class PcmResamplerTest {

    /** 生成 48kHz 的 1kHz 正弦（归一化 float）。 */
    private static float[] sine(int rate, double freq, int n) {
        float[] out = new float[n];
        for (int i = 0; i < n; i++) {
            out[i] = (float) Math.sin(2 * Math.PI * freq * i / rate);
        }
        return out;
    }

    @Test
    public void sameRateIsPassthrough() {
        PcmResampler r = new PcmResampler(16000, 16000);
        assertTrue(r.isPassthrough());
        float[] in = sine(16000, 440, 100);
        assertArrayEquals(in, r.process(in), 0f);
    }

    @Test
    public void downsampleProducesExpectedCount() {
        int inRate = 48000;
        int outRate = 16000;
        int n = 4800;                       // 0.1 秒 @48k
        PcmResampler r = new PcmResampler(inRate, outRate);
        float[] out = r.process(sine(inRate, 1000, n));
        // 线性插值需要多一个样本才能定出最后一个输出，允许 ±2 的偏差
        assertTrue("输出样本数 " + out.length, Math.abs(out.length - n / 3) <= 2);
    }

    @Test
    public void chunkedEqualsWholeBuffer() {
        // 「有状态」的核心性质：分块处理与整块处理结果一致
        int inRate = 44100;
        float[] in = sine(inRate, 1000, 10000);
        PcmResampler whole = new PcmResampler(inRate, 16000);
        float[] expected = whole.process(in);

        PcmResampler chunked = new PcmResampler(inRate, 16000);
        java.util.List<Float> got = new java.util.ArrayList<>();
        int chunk = 137;                    // 故意用不整除的块长
        for (int off = 0; off < in.length; off += chunk) {
            int len = Math.min(chunk, in.length - off);
            float[] part = new float[len];
            System.arraycopy(in, off, part, 0, len);
            for (float v : chunked.process(part)) {
                got.add(v);
            }
        }
        float[] actual = new float[got.size()];
        for (int i = 0; i < actual.length; i++) {
            actual[i] = got.get(i);
        }
        int common = Math.min(expected.length, actual.length);
        assertTrue("长度差异过大", Math.abs(expected.length - actual.length) <= 2);
        for (int i = 0; i < common; i++) {
            assertEquals("第 " + i + " 个样本不一致", expected[i], actual[i], 1e-6f);
        }
    }

    @Test
    public void lowPassSuppressesAboveNyquist() {
        // 48k 采到的 12kHz（超过 16k 输出的 Nyquist）必须被压掉，
        // 否则会折叠回语音频段造成金属音。
        // 用稳态 RMS 判定：IIR 低通起步有一段瞬态，峰值会被瞬态放大，
        // 稳态能量才是「残余混叠」的度量。
        int inRate = 48000;
        PcmResampler r = new PcmResampler(inRate, 16000);
        float[] in = sine(inRate, 12000, 48000);
        float[] out = r.process(in);

        double rmsIn = rms(in, in.length / 2);
        double rmsOut = rms(out, out.length / 2);
        assertTrue("12kHz 残余过大 in=" + rmsIn + " out=" + rmsOut, rmsOut < rmsIn * 0.02);
    }

    @Test
    public void lowPassAttenuationIsMonotonicAboveCutoff() {
        // 截止频率（0.45 * 16k = 7.2kHz）以上必须单调衰减
        int inRate = 48000;
        double prev = Double.MAX_VALUE;
        for (double freq : new double[]{8000, 10000, 12000, 15000, 20000}) {
            float[] in = sine(inRate, freq, 48000);
            float[] out = new PcmResampler(inRate, 16000).process(in);
            double ratio = rms(out, out.length / 2) / rms(in, in.length / 2);
            assertTrue(freq + "Hz 的衰减没有比更低频更大: " + ratio, ratio < prev);
            prev = ratio;
        }
    }

    @Test
    public void passbandIsPreserved() {
        // 1kHz 在通带内，幅度必须基本保持
        int inRate = 48000;
        PcmResampler r = new PcmResampler(inRate, 16000);
        float[] in = sine(inRate, 1000, 4800);
        float[] out = r.process(in);
        double rmsIn = rms(in);
        double rmsOut = rms(out);
        assertTrue("通带幅度损失过大 in=" + rmsIn + " out=" + rmsOut,
                rmsOut > rmsIn * 0.7 && rmsOut < rmsIn * 1.3);
    }

    @Test
    public void outputStaysNormalized() {
        PcmResampler r = new PcmResampler(48000, 16000);
        float[] out = r.process(sine(48000, 300, 4800));
        for (float v : out) {
            assertTrue("输出越界: " + v, v >= -1.5f && v <= 1.5f);
        }
    }

    @Test
    public void resetClearsState() {
        PcmResampler r = new PcmResampler(48000, 16000);
        float[] in = sine(48000, 1000, 1000);
        r.process(in);
        r.reset();
        float[] afterReset = r.process(in);
        float[] fresh = new PcmResampler(48000, 16000).process(in);
        int common = Math.min(afterReset.length, fresh.length);
        for (int i = 0; i < common; i++) {
            assertEquals(afterReset[i], fresh[i], 1e-6f);
        }
    }

    private static double rms(float[] data) {
        return rms(data, 0);
    }

    private static double rms(float[] data, int from) {
        double sum = 0;
        for (int i = from; i < data.length; i++) {
            sum += (double) data[i] * data[i];
        }
        return Math.sqrt(sum / (data.length - from));
    }
}
