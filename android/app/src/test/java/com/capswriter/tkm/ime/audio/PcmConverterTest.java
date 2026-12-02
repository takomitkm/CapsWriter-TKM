package com.capswriter.tkm.ime.audio;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

/**
 * PCM 转换的确定性单测：归一化比例与 Float32LE 小端字节序。
 */
public class PcmConverterTest {

    @Test
    public void normalizationUses32768() {
        short[] pcm = new short[]{0, 32767, -32768, 16384};
        float[] f = PcmConverter.toFloat(pcm);
        assertEquals(0f, f[0], 0f);
        assertEquals(32767f / 32768f, f[1], 1e-7f);
        assertEquals(-1f, f[2], 0f);
        assertEquals(0.5f, f[3], 1e-7f);
    }

    @Test
    public void littleEndianByteOrder() {
        // 1.0f 的 IEEE754 位模式是 0x3F800000，小端字节序为 00 00 80 3F
        float[] one = new float[]{1.0f};
        byte[] bytes = PcmConverter.toFloat32LeBytes(one);
        assertEquals(4, bytes.length);
        assertEquals((byte) 0x00, bytes[0]);
        assertEquals((byte) 0x00, bytes[1]);
        assertEquals((byte) 0x80, bytes[2]);
        assertEquals((byte) 0x3F, bytes[3]);
    }

    @Test
    public void roundTrip() {
        float[] src = new float[]{0f, 0.5f, -0.25f, 1f, -1f, 0.001f};
        float[] back = PcmConverter.fromFloat32LeBytes(PcmConverter.toFloat32LeBytes(src));
        assertEquals(src.length, back.length);
        for (int i = 0; i < src.length; i++) {
            assertEquals(src[i], back[i], 0f);
        }
    }

    @Test
    public void rmsOfSilenceIsZero() {
        assertEquals(0.0, PcmConverter.rms(new float[100]), 1e-9);
    }

    @Test
    public void rmsOfConstantIsMagnitude() {
        float[] data = new float[64];
        java.util.Arrays.fill(data, 0.5f);
        assertEquals(0.5, PcmConverter.rms(data), 1e-6);
    }

    @Test
    public void emptyInputsAreSafe() {
        assertEquals(0, PcmConverter.toFloat(null).length);
        assertEquals(0, PcmConverter.toFloat(new short[0]).length);
        assertEquals(0, PcmConverter.toFloat32LeBytes(null).length);
    }

    @Test(expected = IllegalArgumentException.class)
    public void misalignedBytesRejected() {
        PcmConverter.fromFloat32LeBytes(new byte[3]);
    }

    @Test
    public void int16ScaleConstantMatchesProtocol() {
        assertTrue(PcmConverter.INT16_SCALE == 32768f);
    }
}
