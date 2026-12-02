package com.capswriter.tkm.ime.audio;

/**
 * 录音时长预算的纯逻辑部分（不依赖 Android 框架），便于 JVM 单测。
 *
 * 首版上限：30 秒，**从首帧起计**（不是从按下按钮起计）——
 * 按下到真正出声之间的那段空白不应吃掉用户可说的时间。
 */
public final class RecordingBudget {

    /** 首版录音上限（毫秒），从首帧起计。 */
    public static final long MAX_DURATION_MS = 30_000L;

    private long firstFrameAtMs = -1L;

    /** 记录首帧时刻（重复调用以第一次为准）。 */
    public void markFirstFrame(long nowMs) {
        if (firstFrameAtMs < 0) {
            firstFrameAtMs = nowMs;
        }
    }

    /** 是否已经收到过首帧。 */
    public boolean hasFirstFrame() {
        return firstFrameAtMs >= 0;
    }

    /** 首帧时刻；没有首帧时返回 -1。 */
    public long firstFrameAtMs() {
        return firstFrameAtMs;
    }

    /** 已录时长（毫秒）；没有首帧时返回 0。 */
    public long elapsedMs(long nowMs) {
        if (firstFrameAtMs < 0) {
            return 0L;
        }
        return Math.max(0L, nowMs - firstFrameAtMs);
    }

    /** 是否已达上限。 */
    public boolean isExpired(long nowMs) {
        return elapsedMs(nowMs) >= MAX_DURATION_MS;
    }

    /** 复位。 */
    public void reset() {
        firstFrameAtMs = -1L;
    }
}
