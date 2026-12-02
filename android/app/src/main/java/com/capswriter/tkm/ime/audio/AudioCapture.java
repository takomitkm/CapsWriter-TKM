package com.capswriter.tkm.ime.audio;

import java.util.Arrays;

import android.content.Context;
import android.media.AudioFormat;
import android.media.AudioRecord;
import android.media.MediaRecorder;
import android.os.SystemClock;
import android.util.Log;

/**
 * 麦克风采集（AudioRecord）。
 *
 * 约定：
 *  - 优先申请 16kHz；设备不支持时用设备实际采样率采集，再经
 *    {@link PcmResampler}（有状态低通 + 插值）重采样到 16kHz；
 *  - 采集格式 PCM16LE / 单声道；归一化后按 {@code sample / 32768f} 转 float；
 *  - 首版 30 秒上限，**从首帧起计**（见 {@link RecordingBudget}）；
 *  - 音频只在内存里（回调交给上层），不落盘、不写共享目录。
 */
public class AudioCapture {

    private static final String TAG = "CapsWriterAudio";

    /** 目标采样率（服务端只接受 16kHz）。 */
    public static final int TARGET_RATE = PcmResampler.TARGET;

    /** 采集回调。 */
    public interface Listener {
        /** 采集已开始，actualRate 是设备真实采样率。 */
        void onStarted(int actualRate);

        /** 一段音频（归一化 float，单声道）。 */
        void onAudio(float[] samples);

        /** 采集已停止（用户松手）。 */
        void onStopped();

        /** 采集被取消（会话失效）。 */
        void onCancelled();

        /** 采集出错。 */
        void onError(String code, String message);
    }

    private final Context context;
    private final Listener listener;
    private final RecordingBudget budget = new RecordingBudget();

    private volatile boolean running;
    private volatile boolean cancelled;
    private AudioRecord record;
    private Thread thread;
    private PcmResampler resampler;
    /** 终态只上报一次：用户松手、预算到期、取消三条路径可能同时触发。 */
    private final java.util.concurrent.atomic.AtomicBoolean finished =
            new java.util.concurrent.atomic.AtomicBoolean(true);

    public AudioCapture(Context context, Listener listener) {
        this.context = context.getApplicationContext();
        this.listener = listener;
    }

    /** 是否正在采集。 */
    public boolean isRunning() {
        return running;
    }

    /**
     * 开始采集。会在后台线程读取麦克风。
     *
     * @throws IllegalStateException 无法创建 AudioRecord（权限被撤销等）
     */
    public synchronized void start() {
        if (running) {
            return;
        }
        int rate = openRecord();
        if (rate <= 0) {
            throw new IllegalStateException("无法创建 AudioRecord");
        }
        running = true;
        cancelled = false;
        finished.set(false);
        budget.reset();
        thread = new Thread(this::readLoop, "capswriter-mic");
        thread.start();
    }

    /**
     * 停止采集（用户松手）。
     *
     * 顺序很重要：先置 running=false 让 readLoop 自然跳出，再 join，
     * 最后才 release。反过来的话 release 会在 readLoop 阻塞于 read()
     * 时把 AudioRecord 拆掉，read 永远返回不了，一帧音频都收不到
     * （ZTE A2020U Pro 上实测如此）。
     */
    public void stop() {
        if (!running) {
            return;
        }
        running = false;
        joinReader();
        release();
        if (finished.compareAndSet(false, true)) {
            listener.onStopped();
        }
    }

    /** 等 readLoop 退出；read() 可能阻塞在缓冲周期上，给足时间。 */
    private void joinReader() {
        Thread t = thread;
        thread = null;
        if (t == null) {
            return;
        }
        try {
            t.join(1500);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
    }

    /** 取消采集（会话失效：结果作废，音频丢弃）。顺序同 stop()。 */
    public void cancel() {
        if (!running) {
            cancelled = true;
            return;
        }
        cancelled = true;
        running = false;
        joinReader();
        release();
        if (finished.compareAndSet(false, true)) {
            listener.onCancelled();
        }
    }

    private void release() {
        AudioRecord rec = record;
        record = null;
        if (rec != null) {
            try {
                if (rec.getRecordingState() == AudioRecord.RECORDSTATE_RECORDING) {
                    rec.stop();
                }
            } catch (IllegalStateException ignored) {
                // 已经停了
            }
            rec.release();
        }
    }

    /**
     * 打开麦克风。优先 16kHz；不支持则用设备实际采样率（随后重采样）。
     *
     * @return 实际采样率；失败返回 -1
     */
    private int openRecord() {
        int[] candidates = candidateRates();
        for (int rate : candidates) {
            int minBuffer = AudioRecord.getMinBufferSize(rate,
                    AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT);
            if (minBuffer <= 0) {
                continue;
            }
            AudioRecord rec = null;
            try {
                rec = buildRecord(rate, minBuffer * 4);
            } catch (IllegalArgumentException | UnsupportedOperationException
                    | SecurityException e) {
                Log.w(TAG, "打开麦克风失败 rate=" + rate + ": " + e);
                continue;
            }
            if (rec == null || rec.getState() != AudioRecord.STATE_INITIALIZED) {
                if (rec != null) {
                    rec.release();
                }
                continue;
            }
            this.record = rec;
            int actual = rec.getSampleRate();
            if (actual <= 0) {
                actual = rate;
            }
            this.resampler = actual == PcmResampler.TARGET ? null : new PcmResampler(actual, PcmResampler.TARGET);
            return actual;
        }
        return -1;
    }

    private AudioRecord buildRecord(int rate, int bufferSize) {
        // VOICE_RECOGNITION 优先（带语音增强，适合识别），初始化失败再退 MIC。
        try {
            AudioRecord rec = new AudioRecord(MediaRecorder.AudioSource.VOICE_RECOGNITION,
                    rate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, bufferSize);
            if (rec.getState() == AudioRecord.STATE_INITIALIZED) {
                return rec;
            }
            rec.release();
        } catch (IllegalArgumentException | UnsupportedOperationException ignored) {
            // 试 MIC
        }
        return new AudioRecord(MediaRecorder.AudioSource.MIC,
                rate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, bufferSize);
    }

    private int[] candidateRates() {
        int nativeRate = 0;
        try {
            android.media.AudioManager am =
                    (android.media.AudioManager) context.getSystemService(Context.AUDIO_SERVICE);
            if (am != null) {
                String prop = am.getProperty(android.media.AudioManager.PROPERTY_OUTPUT_SAMPLE_RATE);
                if (prop != null) {
                    nativeRate = Integer.parseInt(prop.trim());
                }
            }
        } catch (RuntimeException ignored) {
            // 取不到就用固定候选
        }
        if (nativeRate <= 0) {
            nativeRate = 48000;
        }
        if (nativeRate == PcmResampler.TARGET) {
            return new int[]{PcmResampler.TARGET};
        }
        return new int[]{PcmResampler.TARGET, nativeRate, 44100};
    }

    private void readLoop() {
        AudioRecord rec = record;
        if (rec == null) {
            fail("mic_open", "麦克风不可用");
            return;
        }
        int actualRate = rec.getSampleRate();
        try {
            rec.startRecording();
        } catch (IllegalStateException | SecurityException e) {
            fail("mic_start", "无法开始录音: " + e.getMessage());
            return;
        }
        listener.onStarted(actualRate);
        // 部分机型 startRecording() 后需要短暂稳定期才出数据，
        // 立刻 read 会连续返回 0（ZTE A2020U Pro 实测）。
        try {
            Thread.sleep(120);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
        short[] buf = new short[4096];
        boolean first = true;
        // 预算到期后要在本线程收尾（释放麦克风 + 通知上层），不能只 break：
        // 否则 running 仍为 true、麦克风一直被占用，上层也永远等不到终态。
        boolean expired = false;
        while (running) {
            int read;
            try {
                // 非阻塞读取：ZTE A2020U Pro 上阻塞 read() 会一直卡到缓冲满，
                // 2 秒的短录音窗口内一帧都拿不到。轮询 + 让出 CPU 更可靠。
                read = rec.read(buf, 0, buf.length, AudioRecord.READ_NON_BLOCKING);
            } catch (IllegalStateException e) {
                if (running) {
                    fail("mic_read", "读取麦克风失败: " + e.getMessage());
                }
                break;
            }
            if (read <= 0) {
                if (read == AudioRecord.ERROR_INVALID_OPERATION || read == AudioRecord.ERROR_BAD_VALUE) {
                    if (running) {
                        fail("mic_read", "读取麦克风出错: " + read);
                    }
                    break;
                }
                try {
                    Thread.sleep(10);
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                    break;
                }
                continue;
            }
            long now = SystemClock.elapsedRealtime();
            if (first) {
                budget.markFirstFrame(now);
                first = false;
            }
            float[] samples = PcmConverter.toFloat(Arrays.copyOf(buf, read));
            if (resampler != null) {
                samples = resampler.process(samples);
            }
            if (samples.length > 0) {
                listener.onAudio(samples);
            }
            if (budget.isExpired(now)) {
                // 到达 30 秒上限：停止采集，由上层收尾（发 end）
                expired = true;
                break;
            }
        }
        if (expired) {
            // 自动收尾：等同用户松手。先清 running 再释放，避免 stop()/cancel() 重复收尾。
            running = false;
            release();
            if (finished.compareAndSet(false, true)) {
                listener.onStopped();
            }
        }
    }

    /**
     * 采集出错：与 stop()/cancel() 互斥，终态只上报一次。
     */
    private void fail(String code, String message) {
        running = false;
        release();
        if (finished.compareAndSet(false, true)) {
            listener.onError(code, message);
        }
    }
}
