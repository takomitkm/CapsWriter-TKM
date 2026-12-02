package com.capswriter.tkm.ime.audio;

import java.util.Arrays;

/**
 * 重采样的纯逻辑部分（不依赖 Android 框架），便于 JVM 单测。
 *
 * 用途：AudioRecord 优先申请 16kHz；设备不支持时用实际采样率采集，
 * 再经「有状态低通 + 线性插值」重采样到 16kHz。
 *
 * 两条关键性质（都有单测覆盖）：
 *  1. **有状态**：低通滤波器状态、插值相位、待用样本队列都跨调用保留，
 *     所以分块调用与一次性调用结果完全一致（不会出现块边界爆音/丢样）。
 *  2. **抗混叠**：降采样前先低通到 0.45 * min(inRate, outRate)，
 *     高频分量被压掉，不会折叠到语音频段。
 */
public final class PcmResampler {

    /** 目标采样率：服务端 v2 协议只接受 16kHz。 */
    public static final int TARGET = 16000;

    private final int inputRate;
    private final int outputRate;
    private final double ratio;          // 每输出 1 个样本需要的输入样本数
    private final Biquad[] filters;      // 2 阶 x2 级联（近似 4 阶巴特沃斯）；直通时为 null
    private double[] queue;             // 待插值样本队列
    private int queueCapacity;
    private int queueHead;
    private int queueSize;
    private long consumed;               // 队首样本的全局下标
    private long pushed;                 // 已产出的滤波样本总数
    private double nextPos;              // 下一个输出样本在滤波流中的位置（可为小数）

    /**
     * @param inputRate  实际采样率（Hz）
     * @param outputRate 目标采样率（Hz）
     */
    public PcmResampler(int inputRate, int outputRate) {
        if (inputRate <= 0 || outputRate <= 0) {
            throw new IllegalArgumentException("采样率必须为正: " + inputRate + "/" + outputRate);
        }
        this.inputRate = inputRate;
        this.outputRate = outputRate;
        this.ratio = (double) inputRate / (double) outputRate;
        if (inputRate == outputRate) {
            this.filters = null;
        } else {
            double cutoff = 0.45 * Math.min(inputRate, outputRate);
            // 4 阶级联（每级 Q=1/sqrt(2)，约等于 8 阶巴特沃斯）：
            // 4 阶在 fc 的 1.67 倍处只有 -18dB，降采样到 16k 时 12kHz 的
            // 残余仍会折叠到 4kHz 造成金属音；8 阶可以压到 -33dB。
            this.filters = new Biquad[]{
                    new Biquad(inputRate, cutoff),
                    new Biquad(inputRate, cutoff),
                    new Biquad(inputRate, cutoff),
                    new Biquad(inputRate, cutoff),
            };
        }
        this.queueCapacity = 64;
        this.queue = new double[queueCapacity];
    }

    public int inputRate() {
        return inputRate;
    }

    public int outputRate() {
        return outputRate;
    }

    /** 是否为直通（同采样率，不滤波不重采样）。 */
    public boolean isPassthrough() {
        return filters == null;
    }

    /** 丢弃所有内部状态（重新开始一条流时调用）。 */
    public void reset() {
        queueHead = 0;
        queueSize = 0;
        consumed = 0;
        pushed = 0;
        nextPos = 0.0;
        if (filters != null) {
            for (Biquad f : filters) {
                f.reset();
            }
        }
    }

    /** PCM16 -> 目标采样率的归一化 float。 */
    public float[] process(short[] pcm) {
        if (pcm == null || pcm.length == 0) {
            return new float[0];
        }
        float[] in = PcmConverter.toFloat(pcm);
        return process(in);
    }

    /** 归一化 float -> 目标采样率的归一化 float。 */
    public float[] process(float[] input) {
        if (input == null || input.length == 0) {
            return new float[0];
        }
        if (isPassthrough()) {
            return Arrays.copyOf(input, input.length);
        }
        for (float v : input) {
            double x = v;
            for (Biquad f : filters) {
                x = f.process(x);
            }
            push(x);
        }
        return drain();
    }

    private void push(double value) {
        if (queueSize == queueCapacity) {
            grow();
        }
        queue[(queueHead + queueSize) % queueCapacity] = value;
        queueSize++;
        pushed++;
    }

    private void grow() {
        int cap = queueCapacity * 2;
        double[] bigger = new double[cap];
        for (int i = 0; i < queueSize; i++) {
            bigger[i] = queue[(queueHead + i) % queueCapacity];
        }
        queue = bigger;
        queueCapacity = cap;
        queueHead = 0;
    }

    private double sampleAt(long globalIndex) {
        int offset = (int) (globalIndex - consumed);
        return queue[(queueHead + offset) % queueCapacity];
    }

    /** 产出所有已可确定的输出样本，并丢掉不再需要的输入样本。 */
    private float[] drain() {
        float[] out = new float[Math.max(4, (int) (queueSize / ratio) + 4)];
        int n = 0;
        while (true) {
            double floorPos = Math.floor(nextPos);
            // 需要 floor(nextPos) 与 floor(nextPos)+1 两个样本
            if (floorPos + 1 > pushed - 1) {
                break;
            }
            long i = (long) floorPos;
            double frac = nextPos - floorPos;
            double a = sampleAt(i);
            double b = sampleAt(i + 1);
            if (n == out.length) {
                out = Arrays.copyOf(out, out.length * 2);
            }
            out[n++] = (float) (a + (b - a) * frac);
            nextPos += ratio;

            // 下一个输出只需要 floor(nextPos) 及其后一个样本，更早的可以丢弃。
            // 注意只能丢已经收到的样本：keepFrom 可能超过 pushed（还没到的），
            // 无条件丢会让 consumed 跑到队列前面，环形缓冲的下标就错位了。
            long keepFrom = (long) Math.floor(nextPos);
            while (consumed < keepFrom && consumed < pushed) {
                queueHead = (queueHead + 1) % queueCapacity;
                queueSize--;
                consumed++;
            }
        }
        return Arrays.copyOf(out, n);
    }

    /** RBJ cookbook 低通 biquad（Q = 1/sqrt(2)）。 */
    private static final class Biquad {
        private final double b0;
        private final double b1;
        private final double b2;
        private final double a1;
        private final double a2;
        private double x1;
        private double x2;
        private double y1;
        private double y2;

        Biquad(int sampleRate, double cutoffHz) {
            double w0 = 2.0 * Math.PI * cutoffHz / sampleRate;
            double cosw = Math.cos(w0);
            double sinw = Math.sin(w0);
            double q = Math.sqrt(2.0) / 2.0;
            double alpha = sinw / (2.0 * q);
            double a0 = 1.0 + alpha;
            b0 = ((1.0 - cosw) / 2.0) / a0;
            b1 = (1.0 - cosw) / a0;
            b2 = ((1.0 - cosw) / 2.0) / a0;
            a1 = (-2.0 * cosw) / a0;
            a2 = (1.0 - alpha) / a0;
        }

        double process(double x) {
            double y = b0 * x + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2;
            x2 = x1;
            x1 = x;
            y2 = y1;
            y1 = y;
            return y;
        }

        void reset() {
            x1 = x2 = y1 = y2 = 0.0;
        }
    }
}
