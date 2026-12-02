package com.capswriter.tkm.ime.audio;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

/**
 * 录音时长预算的确定性单测：30 秒上限，从首帧起计。
 */
public class RecordingBudgetTest {

    @Test
    public void noFirstFrameMeansNoElapsedTime() {
        RecordingBudget b = new RecordingBudget();
        assertFalse(b.hasFirstFrame());
        assertEquals(0L, b.elapsedMs(1000));
        assertFalse(b.isExpired(100000));
    }

    @Test
    public void elapsedCountsFromFirstFrame() {
        RecordingBudget b = new RecordingBudget();
        b.markFirstFrame(1000);
        assertTrue(b.hasFirstFrame());
        assertEquals(500L, b.elapsedMs(1500));
    }

    @Test
    public void firstFrameMarkIsIdempotent() {
        RecordingBudget b = new RecordingBudget();
        b.markFirstFrame(1000);
        b.markFirstFrame(5000);
        assertEquals(1000L, b.firstFrameAtMs());
        assertEquals(0L, b.elapsedMs(1000));
    }

    @Test
    public void expiresAtThirtySeconds() {
        RecordingBudget b = new RecordingBudget();
        b.markFirstFrame(0);
        assertFalse(b.isExpired(29999));
        assertTrue(b.isExpired(30000));
        assertTrue(b.isExpired(45000));
    }

    @Test
    public void resetClearsFirstFrame() {
        RecordingBudget b = new RecordingBudget();
        b.markFirstFrame(0);
        b.reset();
        assertFalse(b.hasFirstFrame());
        assertEquals(0L, b.elapsedMs(99999));
    }

    @Test
    public void limitIsThirtySeconds() {
        assertEquals(30000L, RecordingBudget.MAX_DURATION_MS);
    }
}
