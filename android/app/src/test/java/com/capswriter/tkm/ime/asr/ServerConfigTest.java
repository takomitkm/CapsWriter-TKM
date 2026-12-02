package com.capswriter.tkm.ime.asr;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

/**
 * 服务端配置的确定性单测：完整性判定与缺项明示。
 */
public class ServerConfigTest {

    private static final String FP = "0123456789abcdef0123456789abcdef"
            + "0123456789abcdef0123456789abcdef";

    @Test
    public void completeConfigIsUsable() {
        ServerConfig c = new ServerConfig("192.168.1.10", 6017, "token", FP, "auto", "");
        assertTrue(c.isComplete());
        assertEquals("", c.missingReason());
    }

    @Test
    public void missingHostIsReported() {
        ServerConfig c = new ServerConfig("", 6017, "token", FP, "auto", "");
        assertFalse(c.isComplete());
        assertTrue(c.missingReason().contains("地址"));
    }

    @Test
    public void invalidPortIsReported() {
        ServerConfig c = new ServerConfig("h", 0, "token", FP, "auto", "");
        assertFalse(c.isComplete());
        assertTrue(c.missingReason().contains("端口"));
    }

    @Test
    public void missingTokenIsReported() {
        ServerConfig c = new ServerConfig("h", 6017, "", FP, "auto", "");
        assertFalse(c.isComplete());
        assertTrue(c.missingReason().contains("凭据"));
    }

    @Test
    public void missingFingerprintIsReported() {
        ServerConfig c = new ServerConfig("h", 6017, "token", "", "auto", "");
        assertFalse(c.isComplete());
        assertTrue(c.missingReason().contains("指纹"));
    }

    @Test
    public void fingerprintIsNormalized() {
        ServerConfig c = new ServerConfig("h", 1, "t", "sha256:AA:BB", "auto", "");
        assertEquals("aabb", c.certSha256);
    }

    @Test
    public void languageDefaultsToAuto() {
        ServerConfig c = new ServerConfig("h", 1, "t", FP, "  ", "");
        assertEquals("auto", c.language);
    }

    @Test
    public void toStringDoesNotLeakToken() {
        ServerConfig c = new ServerConfig("h", 1, "super-secret", FP, "auto", "");
        assertFalse(c.toString().contains("super-secret"));
    }
}
