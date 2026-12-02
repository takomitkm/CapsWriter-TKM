package com.capswriter.tkm.ime.asr;

import android.Manifest;
import android.content.Context;
import android.content.pm.PackageManager;
import android.media.AudioFormat;
import android.media.AudioRecord;
import android.media.MediaRecorder;

import java.io.ByteArrayOutputStream;
import java.util.Arrays;

/**
 * 最小录音器：16 kHz / 单声道 / PCM-16，产出 [-1, 1] 的 float PCM。
 *
 * E 批只为本地识别提供可用的采集路径；正式录音交互（按住说话、电平、权限引导）
 * 归后续批次，不在本类扩展。
 */
public final class PcmRecorder {

    public static final int SAMPLE_RATE = 16000;

    private final Context context;
    private AudioRecord record;
    private Thread worker;
    private volatile boolean recording;
    private ByteArrayOutputStream buffer;
    private String lastError;

    public PcmRecorder(Context context) {
        this.context = context.getApplicationContext();
    }

    public static boolean hasRecordPermission(Context context) {
        return context.checkSelfPermission(Manifest.permission.RECORD_AUDIO)
                == PackageManager.PERMISSION_GRANTED;
    }

    public String getLastError() {
        return lastError;
    }

    /** 开始录音；失败返回 false（错误见 {@link #getLastError()}）。 */
    public boolean start() {
        if (recording) {
            return true;
        }
        if (!hasRecordPermission(context)) {
            lastError = "未授予麦克风权限";
            return false;
        }
        int minBuffer = AudioRecord.getMinBufferSize(SAMPLE_RATE,
                AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT);
        if (minBuffer <= 0) {
            lastError = "设备不支持 16 kHz 单声道录音";
            return false;
        }
        try {
            record = new AudioRecord(MediaRecorder.AudioSource.VOICE_RECOGNITION, SAMPLE_RATE,
                    AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT,
                    Math.max(minBuffer * 2, SAMPLE_RATE));
            if (record.getState() != AudioRecord.STATE_INITIALIZED) {
                lastError = "AudioRecord 初始化失败";
                record.release();
                record = null;
                return false;
            }
            buffer = new ByteArrayOutputStream();
            recording = true;
            record.startRecording();
            worker = new Thread(this::loop, "pcm-recorder");
            worker.setDaemon(true);
            worker.start();
            return true;
        } catch (SecurityException e) {
            lastError = "录音权限被拒绝";
            releaseRecord();
            return false;
        } catch (IllegalArgumentException e) {
            lastError = "录音参数不被支持: " + e.getMessage();
            releaseRecord();
            return false;
        }
    }

    private void loop() {
        short[] chunk = new short[1600]; // 100 ms
        while (recording) {
            int read = record.read(chunk, 0, chunk.length);
            if (read > 0) {
                byte[] bytes = new byte[read * 2];
                for (int i = 0; i < read; i++) {
                    short value = chunk[i];
                    bytes[i * 2] = (byte) (value & 0xff);
                    bytes[i * 2 + 1] = (byte) ((value >> 8) & 0xff);
                }
                synchronized (this) {
                    if (buffer != null) {
                        buffer.write(bytes, 0, bytes.length);
                    }
                }
            } else if (read < 0) {
                lastError = "录音读取错误: " + read;
                break;
            }
        }
    }

    /** 停止录音并返回 PCM；未开始时返回空数组。 */
    public float[] stop() {
        if (!recording && record == null) {
            return new float[0];
        }
        recording = false;
        if (worker != null) {
            try {
                worker.join(500);
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
            }
            worker = null;
        }
        byte[] bytes;
        synchronized (this) {
            bytes = buffer != null ? buffer.toByteArray() : new byte[0];
            buffer = null;
        }
        releaseRecord();
        float[] samples = new float[bytes.length / 2];
        for (int i = 0; i < samples.length; i++) {
            short value = (short) ((bytes[i * 2] & 0xff) | (bytes[i * 2 + 1] << 8));
            samples[i] = value / 32768.0f;
        }
        return samples;
    }

    /** 丢弃当前录音。 */
    public void cancel() {
        float[] discarded = stop();
        Arrays.fill(discarded, 0f);
    }

    private void releaseRecord() {
        if (record != null) {
            try {
                if (record.getRecordingState() == AudioRecord.RECORDSTATE_RECORDING) {
                    record.stop();
                }
            } catch (IllegalStateException ignored) {
                // 已停止
            }
            record.release();
            record = null;
        }
    }
}
