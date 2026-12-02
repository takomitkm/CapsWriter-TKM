package com.capswriter.tkm.ime.asr;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.nio.charset.StandardCharsets;
import java.security.KeyFactory;
import java.security.PublicKey;
import java.security.Signature;
import java.security.spec.X509EncodedKeySpec;
import java.util.ArrayList;
import java.util.Base64;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.regex.Pattern;

/**
 * 模型清单校验：RSA 签名 + 结构校验 + 路径安全校验。
 *
 * 信任链：APK 内置公钥（{@link #PINNED_PUBLIC_KEY_BASE64}）固定，私钥只在发布侧保存。
 * 因此攻击者即使替换了模型文件，也无法伪造一份能被 APK 接受的 manifest。
 */
public final class ModelManifestVerifier {

    /** 当前仓库内置的 SenseVoice 清单公钥（X.509 SubjectPublicKeyInfo DER，Base64）。 */
    private static final String PINNED_PUBLIC_KEY_BASE64 =
            "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAsVy/FKiIIWGxzfo2sbpE+8KEfgjdHsd9gCPeIn/YaUyZMLY0qc9wdZrxXZIPnHwj5Rbkh0YI76WrcaceV1HE2mQ8+S6+r7Vyo8a7NzB2l+SVgBkBkVErEiO+uKAZfPjnc+XJuFPzu0Pe++/asHhMupH/FdMFLReCt7hXM1N5xig1L1RTQaE0kn09rgWFnAWfl1rGm9adGpdXIL9Y0baj86IQtF++uOIkXhfUQeiWJCBVKF0y7hKIuJSbMiPGcIOsmw0D/w6Lv3hXhOljCWjU8Euz5FagW4LgNMfbvQquZwKDd+y7fjDLWgowoap7rUCWIhYCTY5kYUufs6y1Z7jU9wIDAQAB";

    public static final String SENSE_VOICE_MODEL_ID = "sensevoice-int8";

    /** 单个模型文件上限 1 GiB：足够 228 MiB 的 int8 模型，同时挡住异常清单。 */
    static final long MAX_FILE_BYTES = 1024L * 1024L * 1024L;
    /** manifest 本身上限 256 KiB。 */
    static final int MAX_MANIFEST_BYTES = 256 * 1024;
    /** 签名（Base64 文本）上限 16 KiB。 */
    static final int MAX_SIGNATURE_BYTES = 16 * 1024;
    /** 清单条目上限。 */
    static final int MAX_FILES = 16;

    private static final Pattern SAFE_FILE_NAME =
            Pattern.compile("^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$");
    private static final Pattern SHA256_HEX = Pattern.compile("^[0-9a-f]{64}$");
    private static final Pattern MODEL_VERSION = Pattern.compile("^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$");

    private static final Set<String> WINDOWS_RESERVED = new HashSet<>();

    static {
        String[] reserved = {
                "CON", "PRN", "AUX", "NUL",
                "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
                "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9"
        };
        for (String name : reserved) {
            WINDOWS_RESERVED.add(name);
        }
    }

    private final String expectedModelId;
    private final PublicKey publicKey;

    public ModelManifestVerifier(String expectedModelId, PublicKey publicKey) {
        if (expectedModelId == null || expectedModelId.isEmpty()) {
            throw new IllegalArgumentException("expectedModelId empty");
        }
        if (publicKey == null) {
            throw new IllegalArgumentException("publicKey null");
        }
        this.expectedModelId = expectedModelId;
        this.publicKey = publicKey;
    }

    /** 生产用校验器：只接受内置公钥签名的 SenseVoice 清单。 */
    public static ModelManifestVerifier forSenseVoice() {
        return new ModelManifestVerifier(SENSE_VOICE_MODEL_ID, decodePublicKey(PINNED_PUBLIC_KEY_BASE64));
    }

    /** 供单测/工具注入自己的公钥。 */
    public static PublicKey decodePublicKey(String base64Der) {
        try {
            byte[] der = Base64.getDecoder().decode(base64Der);
            return KeyFactory.getInstance("RSA").generatePublic(new X509EncodedKeySpec(der));
        } catch (Exception e) {
            throw new IllegalStateException("bad RSA public key", e);
        }
    }

    /**
     * 校验清单的签名与结构。
     *
     * @param manifestBytes model-manifest.json 的原始字节
     * @param signatureBytes model-manifest.sig 的内容（Base64 文本）
     */
    public ModelManifest verify(byte[] manifestBytes, byte[] signatureBytes) throws VerificationException {
        if (manifestBytes == null || manifestBytes.length == 0) {
            throw new VerificationException("清单为空");
        }
        if (manifestBytes.length > MAX_MANIFEST_BYTES) {
            throw new VerificationException("清单过大");
        }
        if (signatureBytes == null || signatureBytes.length == 0) {
            throw new VerificationException("签名为空");
        }
        if (signatureBytes.length > MAX_SIGNATURE_BYTES) {
            throw new VerificationException("签名过大");
        }
        verifySignature(manifestBytes, signatureBytes);
        return parse(manifestBytes);
    }

    private void verifySignature(byte[] manifestBytes, byte[] signatureBytes) throws VerificationException {
        byte[] signature;
        try {
            String text = new String(signatureBytes, StandardCharsets.US_ASCII).trim();
            signature = Base64.getDecoder().decode(text);
        } catch (IllegalArgumentException e) {
            throw new VerificationException("签名不是合法 Base64");
        }
        try {
            Signature verifier = Signature.getInstance("SHA256withRSA");
            verifier.initVerify(publicKey);
            verifier.update(manifestBytes);
            if (!verifier.verify(signature)) {
                throw new VerificationException("签名校验失败");
            }
        } catch (VerificationException e) {
            throw e;
        } catch (Exception e) {
            throw new VerificationException("签名校验异常: " + e.getMessage());
        }
    }

    private ModelManifest parse(byte[] manifestBytes) throws VerificationException {
        JSONObject root;
        try {
            root = new JSONObject(new String(manifestBytes, StandardCharsets.UTF_8));
        } catch (JSONException e) {
            throw new VerificationException("清单不是合法 JSON");
        }
        String format = root.optString("format", "");
        if (!ModelManifest.FORMAT.equals(format)) {
            throw new VerificationException("清单格式不支持: " + format);
        }
        String modelId = root.optString("modelId", "");
        if (!expectedModelId.equals(modelId)) {
            throw new VerificationException("模型 ID 不匹配: " + modelId);
        }
        String modelVersion = root.optString("modelVersion", "");
        if (!MODEL_VERSION.matcher(modelVersion).matches()) {
            throw new VerificationException("模型版本非法: " + modelVersion);
        }
        JSONArray filesJson = root.optJSONArray("files");
        if (filesJson == null || filesJson.length() == 0) {
            throw new VerificationException("清单没有文件条目");
        }
        if (filesJson.length() > MAX_FILES) {
            throw new VerificationException("清单文件条目过多");
        }
        List<ModelManifest.Entry> entries = new ArrayList<>();
        Set<String> seen = new HashSet<>();
        for (int i = 0; i < filesJson.length(); i++) {
            JSONObject item = filesJson.optJSONObject(i);
            if (item == null) {
                throw new VerificationException("文件条目不是对象");
            }
            String name = item.optString("name", "");
            if (!isSafeFileName(name)) {
                throw new VerificationException("不安全的文件名: " + name);
            }
            if (!seen.add(name)) {
                throw new VerificationException("重复的文件名: " + name);
            }
            long size = item.optLong("size", -1);
            if (size < 0 || size > MAX_FILE_BYTES) {
                throw new VerificationException("文件大小非法: " + name + "=" + size);
            }
            String sha256 = item.optString("sha256", "");
            if (!SHA256_HEX.matcher(sha256).matches()) {
                throw new VerificationException("SHA256 格式非法: " + name);
            }
            entries.add(new ModelManifest.Entry(name, size, sha256));
        }
        ModelManifest manifest = new ModelManifest(modelId, modelVersion, entries);
        if (!manifest.hasFile(ModelManifest.MODEL_FILE_NAME)) {
            throw new VerificationException("清单缺少 " + ModelManifest.MODEL_FILE_NAME);
        }
        if (!manifest.hasFile(ModelManifest.TOKENS_FILE_NAME)) {
            throw new VerificationException("清单缺少 " + ModelManifest.TOKENS_FILE_NAME);
        }
        return manifest;
    }

    /**
     * 路径安全：只允许单一文件名，拒绝绝对路径、目录分隔符、上级跳转、盘符/ADS、
     * 隐藏文件以及 Windows 保留设备名。模型文件按名字落在安装目录内，任何带路径的
     * 名字都不接受。
     */
    public static boolean isSafeFileName(String name) {
        if (name == null || name.isEmpty()) {
            return false;
        }
        if (!SAFE_FILE_NAME.matcher(name).matches()) {
            return false;
        }
        if (name.contains("..")) {
            return false;
        }
        if (name.endsWith(".") || name.endsWith(" ")) {
            return false;
        }
        int dot = name.indexOf('.');
        String stem = dot >= 0 ? name.substring(0, dot) : name;
        return !WINDOWS_RESERVED.contains(stem.toUpperCase());
    }

    /** 校验失败原因（用户可见文案与错误分类共用）。 */
    public static final class VerificationException extends Exception {
        public VerificationException(String message) {
            super(message);
        }
    }
}
