package com.capswriter.tkm.ime.asr;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertThrows;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.util.LinkedHashMap;
import java.util.Map;

public class ModelManifestVerifierTest {

    private static Map<String, byte[]> files() {
        return TestManifests.modelFiles("fake-model-bytes", "fake-tokens");
    }

    private static byte[] signedManifest(String version, Map<String, byte[]> files) {
        byte[] manifest = TestManifests.manifest(version, files);
        return manifest;
    }

    private ModelManifest verifyOk(byte[] manifest) throws Exception {
        return TestManifests.VERIFIER.verify(manifest, TestManifests.sign(manifest));
    }

    @Test
    public void validManifestAccepted() throws Exception {
        ModelManifest parsed = verifyOk(signedManifest("2024-07-17", files()));
        assertEquals(ModelManifestVerifier.SENSE_VOICE_MODEL_ID, parsed.getModelId());
        assertEquals("2024-07-17", parsed.getModelVersion());
        assertEquals(2, parsed.getFiles().size());
        assertEquals(Sha256.ofBytes("fake-model-bytes".getBytes(StandardCharsets.UTF_8)),
                parsed.findFile(ModelManifest.MODEL_FILE_NAME).getSha256());
    }

    /**
     * 发布侧用仓库外私钥签的真实清单，必须能被 APK 内置公钥验证。
     * 这条用例同时防止"内置公钥写错/私钥与公钥不配对"。
     */
    @Test
    public void shippedManifestVerifiesWithPinnedProductionKey() throws Exception {
        byte[] manifest = readResource("/model-manifest.json");
        byte[] signature = readResource("/model-manifest.sig");
        ModelManifest parsed = ModelManifestVerifier.forSenseVoice().verify(manifest, signature);
        assertEquals("2024-07-17", parsed.getModelVersion());
        ModelManifest.Entry model = parsed.findFile(ModelManifest.MODEL_FILE_NAME);
        assertNotNull(model);
        assertEquals(239233841L, model.getSize());
        assertEquals("c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51",
                model.getSha256());
    }

    private byte[] readResource(String name) throws Exception {
        try (InputStream input = getClass().getResourceAsStream(name)) {
            assertNotNull("缺少测试资源: " + name, input);
            return input.readAllBytes();
        }
    }

    @Test
    public void tamperedManifestRejected() throws Exception {
        byte[] manifest = signedManifest("2024-07-17", files());
        byte[] signature = TestManifests.sign(manifest);
        String changed = new String(manifest, StandardCharsets.UTF_8).replace("2024-07-17", "2024-07-18");
        assertThrows(ModelManifestVerifier.VerificationException.class,
                () -> TestManifests.VERIFIER.verify(TestManifests.utf8(changed), signature));
    }

    @Test
    public void signatureFromWrongKeyRejected() throws Exception {
        byte[] manifest = signedManifest("2024-07-17", files());
        java.security.KeyPairGenerator generator = java.security.KeyPairGenerator.getInstance("RSA");
        generator.initialize(2048);
        java.security.KeyPair other = generator.generateKeyPair();
        java.security.Signature signer = java.security.Signature.getInstance("SHA256withRSA");
        signer.initSign(other.getPrivate());
        signer.update(manifest);
        byte[] signature = java.util.Base64.getEncoder().encode(signer.sign());
        assertThrows(ModelManifestVerifier.VerificationException.class,
                () -> TestManifests.VERIFIER.verify(manifest, signature));
    }

    @Test
    public void invalidBase64SignatureRejected() throws Exception {
        byte[] manifest = signedManifest("2024-07-17", files());
        assertThrows(ModelManifestVerifier.VerificationException.class,
                () -> TestManifests.VERIFIER.verify(manifest, "not base64!!!".getBytes(StandardCharsets.US_ASCII)));
    }

    @Test
    public void badFormatRejected() throws Exception {
        Map<String, byte[]> files = files();
        String json = new String(TestManifests.manifest("2024-07-17", files), StandardCharsets.UTF_8)
                .replace(ModelManifest.FORMAT, "other-format");
        byte[] manifest = TestManifests.utf8(json);
        assertThrows(ModelManifestVerifier.VerificationException.class,
                () -> TestManifests.VERIFIER.verify(manifest, TestManifests.sign(manifest)));
    }

    @Test
    public void wrongModelIdRejected() throws Exception {
        byte[] manifest = TestManifests.manifest("other-model", "2024-07-17", files());
        assertThrows(ModelManifestVerifier.VerificationException.class,
                () -> TestManifests.VERIFIER.verify(manifest, TestManifests.sign(manifest)));
    }

    @Test
    public void duplicateNamesRejected() throws Exception {
        Map<String, byte[]> files = new LinkedHashMap<>();
        files.put(ModelManifest.MODEL_FILE_NAME, "m".getBytes(StandardCharsets.UTF_8));
        files.put(ModelManifest.TOKENS_FILE_NAME, "t".getBytes(StandardCharsets.UTF_8));
        String json = new String(TestManifests.manifest("2024-07-17", files), StandardCharsets.UTF_8)
                .replace("\"name\": \"" + ModelManifest.TOKENS_FILE_NAME + "\"",
                        "\"name\": \"" + ModelManifest.MODEL_FILE_NAME + "\"");
        byte[] manifest = TestManifests.utf8(json);
        assertThrows(ModelManifestVerifier.VerificationException.class,
                () -> TestManifests.VERIFIER.verify(manifest, TestManifests.sign(manifest)));
    }

    @Test
    public void missingRequiredFileRejected() throws Exception {
        Map<String, byte[]> files = new LinkedHashMap<>();
        files.put(ModelManifest.MODEL_FILE_NAME, "m".getBytes(StandardCharsets.UTF_8));
        byte[] manifest = TestManifests.manifest("2024-07-17", files);
        assertThrows(ModelManifestVerifier.VerificationException.class,
                () -> TestManifests.VERIFIER.verify(manifest, TestManifests.sign(manifest)));
    }

    @Test
    public void unsafeNamesRejectedByRule() {
        String[] bad = {
                "../model.int8.onnx", "/abs.onnx", "sub/model.onnx", "sub\\model.onnx",
                "..", ".hidden", "C:\\evil.onnx", "model.int8.onnx.", "model.int8.onnx ",
                "CON", "com1", "", "a\u0000b"
        };
        for (String name : bad) {
            assertFalse("应拒绝: " + name, ModelManifestVerifier.isSafeFileName(name));
        }
        assertTrue(ModelManifestVerifier.isSafeFileName("model.int8.onnx"));
        assertTrue(ModelManifestVerifier.isSafeFileName("tokens.txt"));
        assertTrue(ModelManifestVerifier.isSafeFileName("sensevoice_v2-int8.onnx"));
    }

    @Test
    public void traversalEntryRejected() throws Exception {
        Map<String, byte[]> files = new LinkedHashMap<>();
        files.put(ModelManifest.MODEL_FILE_NAME, "m".getBytes(StandardCharsets.UTF_8));
        files.put(ModelManifest.TOKENS_FILE_NAME, "t".getBytes(StandardCharsets.UTF_8));
        String json = new String(TestManifests.manifest("2024-07-17", files), StandardCharsets.UTF_8)
                .replace("\"" + ModelManifest.TOKENS_FILE_NAME + "\"", "\"../tokens.txt\"");
        byte[] manifest = TestManifests.utf8(json);
        assertThrows(ModelManifestVerifier.VerificationException.class,
                () -> TestManifests.VERIFIER.verify(manifest, TestManifests.sign(manifest)));
    }

    @Test
    public void malformedShaRejected() throws Exception {
        Map<String, byte[]> files = files();
        String json = new String(TestManifests.manifest("2024-07-17", files), StandardCharsets.UTF_8)
                .replace(Sha256.ofBytes("fake-tokens".getBytes(StandardCharsets.UTF_8)),
                        Sha256.ofBytes("fake-tokens".getBytes(StandardCharsets.UTF_8)).toUpperCase());
        byte[] manifest = TestManifests.utf8(json);
        assertThrows(ModelManifestVerifier.VerificationException.class,
                () -> TestManifests.VERIFIER.verify(manifest, TestManifests.sign(manifest)));
    }

    @Test
    public void emptyManifestRejected() {
        assertThrows(ModelManifestVerifier.VerificationException.class,
                () -> TestManifests.VERIFIER.verify(new byte[0], TestManifests.sign(new byte[0])));
    }
}
