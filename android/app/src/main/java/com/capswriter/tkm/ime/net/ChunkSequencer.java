package com.capswriter.tkm.ime.net;

/**
 * chunk 序号分配器的纯逻辑部分。
 *
 * 服务端（v2_asr.py）的 seq 规则：
 *  - chunk.seq 从 1 开始，严格递增，不允许乱序/重复（乱序直接以 4402 断链）；
 *  - end.seq 必须是「下一个」序号：发了 N 个 chunk 之后为 N+1。
 *
 * 因此这里同时维护「下一个 chunk 序号」和「end 用的序号」。
 */
public final class ChunkSequencer {

    private int nextChunkSeq = 1;

    /** 取下一个 chunk 序号（并递增）。 */
    public int nextChunkSeq() {
        return nextChunkSeq++;
    }

    /** 当前「下一个」序号，用于 end 帧。 */
    public int nextSeq() {
        return nextChunkSeq;
    }

    /** 已分配的 chunk 数。 */
    public int chunkCount() {
        return nextChunkSeq - 1;
    }

    /** 复位（新任务从 1 开始）。 */
    public void reset() {
        nextChunkSeq = 1;
    }
}
