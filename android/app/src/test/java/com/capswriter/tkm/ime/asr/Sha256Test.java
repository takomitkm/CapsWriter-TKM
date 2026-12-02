package com.capswriter.tkm.ime.asr;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import org.junit.Rule;
import org.junit.Test;
import org.junit.rules.TemporaryFolder;

import java.io.File;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;

public class Sha256Test {

    @Rule
    public TemporaryFolder temp = new TemporaryFolder();

    @Test
    public void knownVector() {
        assertEquals("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
                Sha256.ofBytes("abc".getBytes(StandardCharsets.UTF_8)));
    }

    @Test
    public void emptyVector() {
        assertEquals("e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
                Sha256.ofBytes(new byte[0]));
    }

    @Test
    public void fileHashMatchesBytes() throws Exception {
        File file = temp.newFile("model.bin");
        byte[] data = "hello-sensevoice".getBytes(StandardCharsets.UTF_8);
        Files.write(file.toPath(), data);
        assertEquals(Sha256.ofBytes(data), Sha256.ofFile(file));
    }

    @Test
    public void constantTimeCompare() {
        assertTrue(Sha256.constantTimeEqualsHex("abc123", "abc123"));
        assertFalse(Sha256.constantTimeEqualsHex("abc123", "abc124"));
        assertFalse(Sha256.constantTimeEqualsHex("abc123", "abc12"));
        assertFalse(Sha256.constantTimeEqualsHex(null, "abc123"));
    }
}
