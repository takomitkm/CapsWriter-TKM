package com.capswriter.tkm.ime.audio;

import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import org.junit.Rule;
import org.junit.Test;
import org.junit.rules.TemporaryFolder;

import java.io.File;
import java.io.IOException;

/**
 * 音频落盘路径校验的确定性单测：只允许应用私有目录，共享目录一律拒绝。
 */
public class AudioPathPolicyTest {

    @Rule
    public TemporaryFolder tmp = new TemporaryFolder();

    @Test
    public void pathInsideAppDirIsAllowed() throws IOException {
        File filesDir = tmp.newFolder("files");
        File target = new File(filesDir, "audio.pcm");
        assertTrue(AudioPathPolicy.isAppPrivatePath(filesDir, target));
    }

    @Test
    public void pathOutsideAppDirIsRejected() throws IOException {
        File filesDir = tmp.newFolder("files");
        File other = tmp.newFolder("other");
        assertFalse(AudioPathPolicy.isAppPrivatePath(filesDir, new File(other, "audio.pcm")));
    }

    @Test
    public void parentTraversalIsRejected() throws IOException {
        File filesDir = tmp.newFolder("files");
        File escape = new File(filesDir, "../escape/audio.pcm");
        assertFalse(AudioPathPolicy.isAppPrivatePath(filesDir, escape));
    }

    @Test
    public void appDirItselfIsNotAFileTarget() throws IOException {
        File filesDir = tmp.newFolder("files");
        assertFalse(AudioPathPolicy.isAppPrivatePath(filesDir, filesDir));
    }

    @Test
    public void nullInputsRejected() {
        assertFalse(AudioPathPolicy.isAppPrivatePath(null, new File("x")));
        assertFalse(AudioPathPolicy.isAppPrivatePath(new File("x"), null));
    }

    @Test
    public void sharedStoragePathsDetected() {
        assertTrue(AudioPathPolicy.isSharedStoragePath("/sdcard/Music/a.pcm"));
        assertTrue(AudioPathPolicy.isSharedStoragePath("/storage/emulated/0/a.pcm"));
        assertTrue(AudioPathPolicy.isSharedStoragePath("/mnt/sdcard/a.pcm"));
        assertFalse(AudioPathPolicy.isSharedStoragePath("/data/user/0/com.capswriter.tkm.ime/files/a.pcm"));
        assertFalse(AudioPathPolicy.isSharedStoragePath(null));
    }
}
