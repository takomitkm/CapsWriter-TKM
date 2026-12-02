package com.capswriter.tkm.ime.net;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

import java.util.UUID;

/**
 * chunk 序号分配器的确定性单测。
 *
 * 对应服务端 v2_asr.py 的规则：chunk.seq 从 1 严格递增，
 * end.seq 必须是「下一个」序号（发了 N 个 chunk 后为 N+1）。
 */
public class ChunkSequencerTest {

    @Test
    public void firstChunkSeqIsOne() {
        ChunkSequencer s = new ChunkSequencer();
        assertEquals(1, s.nextChunkSeq());
    }

    @Test
    public void seqIncrementsByOne() {
        ChunkSequencer s = new ChunkSequencer();
        assertEquals(1, s.nextChunkSeq());
        assertEquals(2, s.nextChunkSeq());
        assertEquals(3, s.nextChunkSeq());
        assertEquals(3, s.chunkCount());
    }

    @Test
    public void nextSeqIsOneMoreThanLastChunk() {
        ChunkSequencer s = new ChunkSequencer();
        s.nextChunkSeq();
        s.nextChunkSeq();
        s.nextChunkSeq();
        // end 帧带的 seq 必须是下一个序号 = 4
        assertEquals(4, s.nextSeq());
    }

    @Test
    public void nextSeqBeforeAnyChunkIsOne() {
        ChunkSequencer s = new ChunkSequencer();
        assertEquals(1, s.nextSeq());
        assertEquals(0, s.chunkCount());
    }

    @Test
    public void resetRestartsAtOne() {
        ChunkSequencer s = new ChunkSequencer();
        s.nextChunkSeq();
        s.nextChunkSeq();
        s.reset();
        assertEquals(1, s.nextChunkSeq());
        assertEquals(1, s.chunkCount());
    }

    @Test
    public void taskIdIsParsableUuid() {
        // 服务端用 uuid.UUID(task_id) 解析，格式不对会直接被拒
        String id = V2Protocol.newTaskId();
        assertEquals(id, UUID.fromString(id).toString());
    }
}
