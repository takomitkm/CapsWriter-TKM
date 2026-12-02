package com.capswriter.tkm.ime.audio;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

/**
 * 短/静音分类的确定性单测：状态名与服务端 schema 一致。
 */
public class AudioQualityTest {

    private static float[] constant(float value, int n) {
        float[] out = new float[n];
        java.util.Arrays.fill(out, value);
        return out;
    }

    @Test
    public void tooShortIsNoInput() {
        // 50ms < 100ms
        assertEquals(AudioQuality.STATUS_NO_INPUT,
                AudioQuality.classify(50, constant(0.5f, 800)));
    }

    @Test
    public void emptyIsNoInput() {
        assertEquals(AudioQuality.STATUS_NO_INPUT, AudioQuality.classify(1000, new float[0]));
        assertEquals(AudioQuality.STATUS_NO_INPUT, AudioQuality.classify(1000, null));
    }

    @Test
    public void digitalSilenceIsNoSpeech() {
        float[] silence = constant(0f, 16000);
        assertEquals(AudioQuality.STATUS_NO_SPEECH, AudioQuality.classify(1000, silence));
    }

    @Test
    public void quietButAudibleIsOk() {
        // 幅度 0.01 高于静音阈值 0.003
        float[] quiet = constant(0.01f, 16000);
        assertEquals(AudioQuality.STATUS_OK, AudioQuality.classify(1000, quiet));
    }

    @Test
    public void speechIsOk() {
        float[] loud = constant(0.3f, 16000);
        assertEquals(AudioQuality.STATUS_OK, AudioQuality.classify(1000, loud));
    }

    @Test
    public void maxFrameRmsSeesSpeechInLongSilence() {
        // 30 秒里只有 0.2 秒有人声：整段 RMS 会被稀释，
        // 但最大帧 RMS 必须仍然判定为有声音。
        float[] mostly = new float[480000];
        for (int i = 0; i < 3200; i++) {
            mostly[100000 + i] = 0.2f;
        }
        float maxRms = AudioQuality.maxFrameRms(mostly);
        assertTrue("最大帧 RMS 过低: " + maxRms, maxRms > AudioQuality.SILENCE_RMS);
        assertEquals(AudioQuality.STATUS_OK,
                AudioQuality.classifyByMaxFrameRms(30000, maxRms));
    }

    @Test
    public void classifyByMaxFrameRmsShortIsNoInput() {
        assertEquals(AudioQuality.STATUS_NO_INPUT,
                AudioQuality.classifyByMaxFrameRms(50, 1f));
    }

    @Test
    public void statusNamesMatchServerVocabulary() {
        assertEquals("no_input", AudioQuality.STATUS_NO_INPUT);
        assertEquals("no_speech", AudioQuality.STATUS_NO_SPEECH);
        assertEquals("ok", AudioQuality.STATUS_OK);
    }
}
