package com.capswriter.tkm.ime.asr;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

import java.io.File;
import java.util.List;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;

public class OfflineAsrEngineTest {

    private static final File MODEL_DIR = new File("model");

    @Test
    public void tasksRunSeriallyOnSingleBackgroundThread() throws Exception {
        RecordingBackend backend = new RecordingBackend(0);
        OfflineAsrEngine engine = new OfflineAsrEngine(backend);
        CountDownLatch done = new CountDownLatch(3);
        List<String> results = new CopyOnWriteArrayList<>();
        for (int i = 1; i <= 3; i++) {
            final int index = i;
            engine.submit(MODEL_DIR, new float[]{0.1f}, 16000, new OfflineAsrEngine.Callback() {
                @Override
                public void onResult(String text) {
                    results.add(text);
                    done.countDown();
                }

                @Override
                public void onError(String message) {
                    done.countDown();
                }
            });
        }
        assertTrue(done.await(5, TimeUnit.SECONDS));
        assertEquals(3, results.size());
        assertEquals("text-1", results.get(0));
        assertEquals("text-3", results.get(2));
        assertEquals(3, backend.threads.size());
        for (String thread : backend.threads) {
            assertEquals("offline-asr", thread);
        }
    }

    @Test
    public void cancelPendingDiscardsInFlightAndQueuedResults() throws Exception {
        RecordingBackend backend = new RecordingBackend(300);
        OfflineAsrEngine engine = new OfflineAsrEngine(backend);
        CountDownLatch started = new CountDownLatch(1);
        backend.started = started;
        AtomicInteger callbacks = new AtomicInteger();
        OfflineAsrEngine.Callback callback = new OfflineAsrEngine.Callback() {
            @Override
            public void onResult(String text) {
                callbacks.incrementAndGet();
            }

            @Override
            public void onError(String message) {
                callbacks.incrementAndGet();
            }
        };
        engine.submit(MODEL_DIR, new float[]{0.1f}, 16000, callback);
        assertTrue(started.await(2, TimeUnit.SECONDS));
        engine.submit(MODEL_DIR, new float[]{0.2f}, 16000, callback);
        engine.cancelPending();
        assertTrue(backend.finished.await(5, TimeUnit.SECONDS));
        Thread.sleep(100);
        assertEquals(0, callbacks.get());
    }

    @Test
    public void emptyAudioReportsError() {
        OfflineAsrEngine engine = new OfflineAsrEngine(new RecordingBackend(0));
        CountDownLatch done = new CountDownLatch(1);
        List<String> errors = new CopyOnWriteArrayList<>();
        engine.submit(MODEL_DIR, new float[0], 16000, new OfflineAsrEngine.Callback() {
            @Override
            public void onResult(String text) {
                done.countDown();
            }

            @Override
            public void onError(String message) {
                errors.add(message);
                done.countDown();
            }
        });
        try {
            assertTrue(done.await(1, TimeUnit.SECONDS));
        } catch (InterruptedException e) {
            throw new AssertionError(e);
        }
        assertFalse(errors.isEmpty());
    }

    /** 记录调用顺序/线程并可选延迟的假后端。 */
    private static final class RecordingBackend implements OfflineAsrEngine.Backend {
        private final long delayMs;
        private final AtomicInteger sequence = new AtomicInteger();
        final List<String> threads = new CopyOnWriteArrayList<>();
        CountDownLatch started = new CountDownLatch(0);
        final CountDownLatch finished = new CountDownLatch(1);

        RecordingBackend(long delayMs) {
            this.delayMs = delayMs;
        }

        @Override
        public String transcribe(File modelDir, float[] samples, int sampleRate) {
            threads.add(Thread.currentThread().getName());
            int index = sequence.incrementAndGet();
            started.countDown();
            if (delayMs > 0) {
                try {
                    Thread.sleep(delayMs);
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                }
            }
            finished.countDown();
            return "text-" + index;
        }

        @Override
        public void close() {
        }
    }
}
