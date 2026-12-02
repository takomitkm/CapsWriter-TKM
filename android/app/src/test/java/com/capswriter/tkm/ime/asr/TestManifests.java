package com.capswriter.tkm.ime.asr;

import org.json.JSONArray;
import org.json.JSONObject;

import java.nio.charset.StandardCharsets;
import java.security.KeyPair;
import java.security.KeyPairGenerator;
import java.security.PrivateKey;
import java.security.Signature;
import java.util.Base64;
import java.util.LinkedHashMap;
import java.util.Map;

/** 单测用清单/签名工厂（RSA 2048 动态生成，不依赖仓库里的生产私钥）。 */
final class TestManifests {

    static final ModelManifestVerifier VERIFIER;
    private static final PrivateKey PRIVATE_KEY;

    static {
        try {
            KeyPairGenerator generator = KeyPairGenerator.getInstance("RSA");
            generator.initialize(2048);
            KeyPair pair = generator.generateKeyPair();
            PRIVATE_KEY = pair.getPrivate();
            VERIFIER = new ModelManifestVerifier(ModelManifestVerifier.SENSE_VOICE_MODEL_ID, pair.getPublic());
        } catch (Exception e) {
            throw new ExceptionInInitializerError(e);
        }
    }

    private TestManifests() {
    }

    static Map<String, byte[]> modelFiles(String modelContent, String tokensContent) {
        Map<String, byte[]> files = new LinkedHashMap<>();
        files.put(ModelManifest.MODEL_FILE_NAME, utf8(modelContent));
        files.put(ModelManifest.TOKENS_FILE_NAME, utf8(tokensContent));
        return files;
    }

    static byte[] manifest(String modelVersion, Map<String, byte[]> files) {
        return manifest(ModelManifestVerifier.SENSE_VOICE_MODEL_ID, modelVersion, files);
    }

    static byte[] manifest(String modelId, String modelVersion, Map<String, byte[]> files) {
        try {
            JSONArray array = new JSONArray();
            for (Map.Entry<String, byte[]> entry : files.entrySet()) {
                JSONObject item = new JSONObject();
                item.put("name", entry.getKey());
                item.put("size", entry.getValue().length);
                item.put("sha256", Sha256.ofBytes(entry.getValue()));
                array.put(item);
            }
            JSONObject root = new JSONObject();
            root.put("format", ModelManifest.FORMAT);
            root.put("modelId", modelId);
            root.put("modelVersion", modelVersion);
            root.put("files", array);
            return utf8(root.toString(2));
        } catch (Exception e) {
            throw new IllegalStateException(e);
        }
    }

    static byte[] sign(byte[] manifestBytes) {
        try {
            Signature signer = Signature.getInstance("SHA256withRSA");
            signer.initSign(PRIVATE_KEY);
            signer.update(manifestBytes);
            byte[] signature = signer.sign();
            return utf8(Base64.getEncoder().encodeToString(signature));
        } catch (Exception e) {
            throw new IllegalStateException(e);
        }
    }

    static byte[] utf8(String text) {
        return text.getBytes(StandardCharsets.UTF_8);
    }
}
