package com.capswriter.tkm.ime.asr;

import com.k2fsa.sherpa.onnx.FeatureConfig;
import com.k2fsa.sherpa.onnx.OfflineModelConfig;
import com.k2fsa.sherpa.onnx.OfflineRecognizer;
import com.k2fsa.sherpa.onnx.OfflineRecognizerConfig;
import com.k2fsa.sherpa.onnx.OfflineRecognizerResult;
import com.k2fsa.sherpa.onnx.OfflineSenseVoiceModelConfig;
import com.k2fsa.sherpa.onnx.OfflineStream;

import java.io.File;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.ThreadFactory;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * 端侧离线识别引擎（sherpa-onnx + SenseVoiceSmall int8）。
 *
 * 线程模型：
 *  - 所有加载/推理都在唯一的后台线程执行（单任务队列，天然串行，避免多线程抢占 CPU）；
 *  - {@link #submit} 调用线程只负责入队，立即返回；
 *  - {@link #cancelPending()} 递增代次，队列中/正在执行的任务在产出时发现代次过期即丢弃结果
 *    （"取消即放弃结果"，不会迟到上屏）。
 *
 * 回调在后台线程触发，调用方需自行切回主线程。
 */
public final class OfflineAsrEngine {

    public interface Callback {
        void onResult(String text);

        void onError(String message);
    }

    /** 可注入的识别后端，便于 JVM 单测验证队列/取消语义（不加载 native）。 */
    interface Backend {
        String transcribe(File modelDir, float[] samples, int sampleRate);

        void close();
    }

    private final ExecutorService executor;
    private final Backend backend;
    /** 取消代次：只有 cancelPending/release 会递增，submit 捕获提交时的值。 */
    private final AtomicInteger cancellationEpoch = new AtomicInteger(0);
    private volatile boolean released;

    public OfflineAsrEngine() {
        this(new SherpaBackend());
    }

    OfflineAsrEngine(Backend backend) {
        this.backend = backend;
        ThreadFactory factory = runnable -> {
            Thread thread = new Thread(runnable, "offline-asr");
            thread.setDaemon(true);
            return thread;
        };
        this.executor = Executors.newSingleThreadExecutor(factory);
    }

    /**
     * 提交一段 16 kHz 单声道 float PCM（[-1, 1]）做识别。
     * 返回前不会做任何重活；识别完成后回调 {@link Callback#onResult} 或 {@link Callback#onError}。
     */
    public void submit(File modelDir, float[] samples, int sampleRate, Callback callback) {
        if (callback == null) {
            throw new IllegalArgumentException("callback null");
        }
        if (released) {
            callback.onError("识别引擎已释放");
            return;
        }
        if (samples == null || samples.length == 0) {
            callback.onError("音频为空");
            return;
        }
        final int epoch = cancellationEpoch.get();
        executor.execute(() -> {
            if (epoch != cancellationEpoch.get()) {
                return;
            }
            try {
                String text = backend.transcribe(modelDir, samples, sampleRate);
                if (epoch != cancellationEpoch.get()) {
                    return; // 已取消：丢弃结果
                }
                callback.onResult(text == null ? "" : text.trim());
            } catch (Throwable t) {
                if (epoch == cancellationEpoch.get()) {
                    String message = t.getMessage() != null ? t.getMessage() : t.getClass().getSimpleName();
                    callback.onError(message);
                }
            }
        });
    }

    /** 取消所有未完成请求；正在执行的任务结束时会丢弃结果。 */
    public void cancelPending() {
        cancellationEpoch.incrementAndGet();
    }

    /** 释放 native 资源并关闭后台线程（异步收尾）。 */
    public void release() {
        if (released) {
            return;
        }
        released = true;
        cancellationEpoch.incrementAndGet();
        try {
            executor.execute(backend::close);
        } catch (RuntimeException ignored) {
            // 执行器已关闭时直接返回；进程退出会回收 native 资源。
        }
        executor.shutdown();
    }

    /** 生产后端：真正加载 sherpa-onnx。 */
    private static final class SherpaBackend implements Backend {
        private OfflineRecognizer recognizer;
        private File loadedDir;

        @Override
        public synchronized String transcribe(File modelDir, float[] samples, int sampleRate) {
            if (modelDir == null) {
                throw new IllegalStateException("模型未安装");
            }
            if (sampleRate != 16000) {
                throw new IllegalStateException("仅支持 16 kHz 音频，收到 " + sampleRate);
            }
            OfflineRecognizer current = ensureLoaded(modelDir);
            OfflineStream stream = current.createStream();
            try {
                stream.acceptWaveform(samples, sampleRate);
                current.decode(stream);
                OfflineRecognizerResult result = current.getResult(stream);
                String text = result.getText();
                return text == null ? "" : text.trim();
            } finally {
                stream.release();
            }
        }

        private OfflineRecognizer ensureLoaded(File modelDir) {
            if (recognizer != null && modelDir.equals(loadedDir)) {
                return recognizer;
            }
            closeLocked();

            OfflineModelConfig modelConfig = new OfflineModelConfig();
            modelConfig.setModelType("sense_voice");
            modelConfig.setTokens(new File(modelDir, ModelManifest.TOKENS_FILE_NAME).getAbsolutePath());
            modelConfig.setNumThreads(2);
            modelConfig.setDebug(false);

            OfflineSenseVoiceModelConfig senseVoice = new OfflineSenseVoiceModelConfig();
            senseVoice.setModel(new File(modelDir, ModelManifest.MODEL_FILE_NAME).getAbsolutePath());
            senseVoice.setLanguage("auto");
            senseVoice.setUseInverseTextNormalization(true);
            modelConfig.setSenseVoice(senseVoice);

            OfflineRecognizerConfig config = new OfflineRecognizerConfig();
            config.setFeatConfig(new FeatureConfig(16000, 80, 0.0f));
            config.setModelConfig(modelConfig);

            recognizer = new OfflineRecognizer(null, config);
            loadedDir = modelDir;
            return recognizer;
        }

        @Override
        public synchronized void close() {
            closeLocked();
        }

        private void closeLocked() {
            if (recognizer != null) {
                recognizer.release();
                recognizer = null;
            }
            loadedDir = null;
        }
    }
}
