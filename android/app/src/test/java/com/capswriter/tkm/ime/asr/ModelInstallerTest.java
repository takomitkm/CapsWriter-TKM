package com.capswriter.tkm.ime.asr;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import org.junit.Assume;
import org.junit.Rule;
import org.junit.Test;
import org.junit.rules.TemporaryFolder;

import java.io.ByteArrayInputStream;
import java.io.File;
import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.CopyOnWriteArrayList;

public class ModelInstallerTest {

    @Rule
    public TemporaryFolder temp = new TemporaryFolder();

    private ModelInstaller newInstaller() throws IOException {
        return new ModelInstaller(temp.newFolder("offline-models"), TestManifests.VERIFIER);
    }

    private static boolean install(ModelInstaller installer, String version, Map<String, byte[]> content) {
        byte[] manifest = TestManifests.manifest(version, content);
        Map<String, byte[]> source = new LinkedHashMap<>(content);
        source.put(ModelManifest.MANIFEST_FILE_NAME, manifest);
        source.put(ModelManifest.SIGNATURE_FILE_NAME, TestManifests.sign(manifest));
        return installer.install(new MapSource(source));
    }

    private static boolean installTampered(ModelInstaller installer, String version,
                                           Map<String, byte[]> declared, Map<String, byte[]> actual) {
        byte[] manifest = TestManifests.manifest(version, declared);
        Map<String, byte[]> source = new LinkedHashMap<>(actual);
        source.put(ModelManifest.MANIFEST_FILE_NAME, manifest);
        source.put(ModelManifest.SIGNATURE_FILE_NAME, TestManifests.sign(manifest));
        return installer.install(new MapSource(source));
    }

    @Test
    public void freshInstallSucceeds() throws Exception {
        ModelInstaller installer = newInstaller();
        assertTrue(install(installer, "2024-07-17", TestManifests.modelFiles("model-v1", "tokens-v1")));
        assertEquals(ModelInstaller.State.INSTALLED, installer.getState());
        File dir = installer.getActiveModelDir();
        assertNotNull(dir);
        assertTrue(new File(dir, ModelManifest.MODEL_FILE_NAME).isFile());
        assertTrue(new File(dir, ModelManifest.TOKENS_FILE_NAME).isFile());
        assertTrue(new File(dir, ModelManifest.MANIFEST_FILE_NAME).isFile());
        assertTrue(new File(dir, ModelManifest.SIGNATURE_FILE_NAME).isFile());
        assertEquals("model-v1", read(new File(dir, ModelManifest.MODEL_FILE_NAME)));
    }

    @Test
    public void upgradeSwitchesCurrentAndKeepsPrevious() throws Exception {
        ModelInstaller installer = newInstaller();
        assertTrue(install(installer, "2024-07-17", TestManifests.modelFiles("model-v1", "tokens-v1")));
        String v1 = installer.getActiveVersion();
        assertTrue(install(installer, "2024-07-18", TestManifests.modelFiles("model-v2", "tokens-v2")));
        String v2 = installer.getActiveVersion();
        assertFalse(v1.equals(v2));
        assertEquals(ModelInstaller.State.INSTALLED, installer.getState());
        assertEquals("model-v2", read(new File(installer.getActiveModelDir(), ModelManifest.MODEL_FILE_NAME)));
        assertEquals(v1, read(new File(installer.getBaseDir(), "previous")).trim());
    }

    @Test
    public void corruptInstallKeepsOldVersion() throws Exception {
        ModelInstaller installer = newInstaller();
        assertTrue(install(installer, "2024-07-17", TestManifests.modelFiles("model-v1", "tokens-v1")));
        String v1 = installer.getActiveVersion();

        Map<String, byte[]> declared = TestManifests.modelFiles("model-v2", "tokens-v2");
        Map<String, byte[]> actual = TestManifests.modelFiles("model-v2-BAD", "tokens-v2");
        assertFalse(installTampered(installer, "2024-07-18", declared, actual));

        assertEquals(ModelInstaller.State.INSTALLED, installer.getState());
        assertEquals(v1, installer.getActiveVersion());
        assertEquals("model-v1", read(new File(installer.getActiveModelDir(), ModelManifest.MODEL_FILE_NAME)));
    }

    @Test
    public void corruptInstallWithoutOldVersionLeavesNotInstalled() throws Exception {
        ModelInstaller installer = newInstaller();
        Map<String, byte[]> declared = TestManifests.modelFiles("model-v1", "tokens-v1");
        Map<String, byte[]> actual = TestManifests.modelFiles("bad", "tokens-v1");
        assertFalse(installTampered(installer, "2024-07-17", declared, actual));
        assertEquals(ModelInstaller.State.NOT_INSTALLED, installer.getState());
        assertNull(installer.getActiveModelDir());
    }

    @Test
    public void refreshRollsBackCorruptCurrentToPrevious() throws Exception {
        ModelInstaller installer = newInstaller();
        assertTrue(install(installer, "2024-07-17", TestManifests.modelFiles("model-v1", "tokens-v1")));
        String v1 = installer.getActiveVersion();
        assertTrue(install(installer, "2024-07-18", TestManifests.modelFiles("model-v2", "tokens-v2")));
        File v2Dir = installer.getActiveModelDir();

        Files.write(new File(v2Dir, ModelManifest.MODEL_FILE_NAME).toPath(),
                "corrupted".getBytes(StandardCharsets.UTF_8));
        installer.refresh();

        assertEquals(ModelInstaller.State.INSTALLED, installer.getState());
        assertEquals(v1, installer.getActiveVersion());
        assertEquals("model-v1", read(new File(installer.getActiveModelDir(), ModelManifest.MODEL_FILE_NAME)));
        assertFalse(new File(installer.getBaseDir(), "previous").exists());
    }

    @Test
    public void refreshWithoutPreviousGoesNotInstalled() throws Exception {
        ModelInstaller installer = newInstaller();
        assertTrue(install(installer, "2024-07-17", TestManifests.modelFiles("model-v1", "tokens-v1")));
        File dir = installer.getActiveModelDir();
        Files.write(new File(dir, ModelManifest.TOKENS_FILE_NAME).toPath(),
                "corrupted".getBytes(StandardCharsets.UTF_8));
        installer.refresh();
        assertEquals(ModelInstaller.State.NOT_INSTALLED, installer.getState());
        assertNull(installer.getActiveModelDir());
    }

    @Test
    public void installReportsStateTransitions() throws Exception {
        ModelInstaller installer = newInstaller();
        List<String> states = new CopyOnWriteArrayList<>();
        installer.addListener((state, detail) -> states.add(state.name()));
        assertTrue(install(installer, "2024-07-17", TestManifests.modelFiles("m", "t")));
        assertTrue(states.contains(ModelInstaller.State.VERIFYING.name()));
        assertEquals(ModelInstaller.State.INSTALLED.name(), states.get(states.size() - 1));

        File dir = installer.getActiveModelDir();
        Files.write(new File(dir, ModelManifest.MODEL_FILE_NAME).toPath(),
                "corrupted".getBytes(StandardCharsets.UTF_8));
        installer.refresh();
        assertTrue(states.contains(ModelInstaller.State.ROLLING_BACK.name()));
    }

    @Test
    public void reinstallSameManifestReusesVersionDir() throws Exception {
        ModelInstaller installer = newInstaller();
        Map<String, byte[]> content = TestManifests.modelFiles("same", "same");
        assertTrue(install(installer, "2024-07-17", content));
        String first = installer.getActiveVersion();
        assertTrue(install(installer, "2024-07-17", content));
        assertEquals(first, installer.getActiveVersion());
        File[] versionDirs = new File(installer.getBaseDir(), "versions").listFiles(File::isDirectory);
        assertNotNull(versionDirs);
        assertEquals(1, versionDirs.length);
    }

    @Test
    public void traversalManifestIsRejectedBeforeWriting() throws Exception {
        ModelInstaller installer = newInstaller();
        Map<String, byte[]> files = new LinkedHashMap<>();
        files.put(ModelManifest.MODEL_FILE_NAME, "m".getBytes(StandardCharsets.UTF_8));
        files.put(ModelManifest.TOKENS_FILE_NAME, "t".getBytes(StandardCharsets.UTF_8));
        String json = new String(TestManifests.manifest("2024-07-17", files), StandardCharsets.UTF_8)
                .replace("\"" + ModelManifest.TOKENS_FILE_NAME + "\"", "\"../escape.txt\"");
        byte[] manifest = TestManifests.utf8(json);
        Map<String, byte[]> source = new LinkedHashMap<>(files);
        source.put(ModelManifest.MANIFEST_FILE_NAME, manifest);
        source.put(ModelManifest.SIGNATURE_FILE_NAME, TestManifests.sign(manifest));
        assertFalse(installer.install(new MapSource(source)));
        assertEquals(ModelInstaller.State.NOT_INSTALLED, installer.getState());
        assertFalse(new File(installer.getBaseDir().getParentFile(), "escape.txt").exists());
    }

    @Test
    public void symlinkInVersionDirRejected() throws Exception {
        ModelInstaller installer = newInstaller();
        assertTrue(install(installer, "2024-07-17", TestManifests.modelFiles("model", "tokens")));
        File dir = installer.getActiveModelDir();
        File outside = temp.newFile("outside.bin");
        try {
            Files.createSymbolicLink(new File(dir, "link.bin").toPath(), outside.toPath());
        } catch (UnsupportedOperationException | IOException e) {
            Assume.assumeTrue("当前文件系统不支持创建符号链接: " + e, false);
            return;
        }
        installer.refresh();
        assertEquals(ModelInstaller.State.NOT_INSTALLED, installer.getState());
    }

    @Test
    public void emptySourceFails() throws Exception {
        ModelInstaller installer = newInstaller();
        assertFalse(installer.install(new MapSource(new LinkedHashMap<>())));
        assertEquals(ModelInstaller.State.NOT_INSTALLED, installer.getState());
    }

    private static String read(File file) throws IOException {
        return new String(Files.readAllBytes(file.toPath()), StandardCharsets.UTF_8);
    }

    /** 内存文件来源，模拟 SAF 多选结果。 */
    private static final class MapSource implements ModelInstaller.Source {
        private final Map<String, byte[]> files;

        MapSource(Map<String, byte[]> files) {
            this.files = files;
        }

        @Override
        public Set<String> list() {
            return files.keySet();
        }

        @Override
        public InputStream open(String name) throws IOException {
            byte[] data = files.get(name);
            if (data == null) {
                throw new IOException("missing: " + name);
            }
            return new ByteArrayInputStream(data);
        }
    }
}
