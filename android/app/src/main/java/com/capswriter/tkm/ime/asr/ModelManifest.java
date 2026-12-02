package com.capswriter.tkm.ime.asr;

import java.util.ArrayList;
import java.util.Collections;
import java.util.List;

/**
 * 已签名模型清单的解析结果（纯数据对象，不依赖 Android）。
 *
 * 清单文件 model-manifest.json 的格式（UTF-8 JSON）：
 * <pre>
 * {
 *   "format": "capswriter-model-manifest-v1",
 *   "modelId": "sensevoice-int8",
 *   "modelVersion": "2024-07-17",
 *   "files": [
 *     {"name": "model.int8.onnx", "size": 239233841, "sha256": "..."},
 *     {"name": "tokens.txt", "size": 315894, "sha256": "..."}
 *   ]
 * }
 * </pre>
 * 签名 model-manifest.sig 是对 model-manifest.json <b>原始字节</b> 的
 * SHA256withRSA 签名（Base64 文本），不做任何 JSON 重序列化，避免规范化差异。
 */
public final class ModelManifest {

    public static final String FORMAT = "capswriter-model-manifest-v1";
    public static final String MANIFEST_FILE_NAME = "model-manifest.json";
    public static final String SIGNATURE_FILE_NAME = "model-manifest.sig";
    public static final String MODEL_FILE_NAME = "model.int8.onnx";
    public static final String TOKENS_FILE_NAME = "tokens.txt";

    /** 单个文件条目。 */
    public static final class Entry {
        private final String name;
        private final long size;
        private final String sha256;

        Entry(String name, long size, String sha256) {
            this.name = name;
            this.size = size;
            this.sha256 = sha256;
        }

        public String getName() {
            return name;
        }

        public long getSize() {
            return size;
        }

        public String getSha256() {
            return sha256;
        }

        @Override
        public String toString() {
            return name + "(" + size + " bytes, sha256=" + sha256 + ")";
        }
    }

    private final String modelId;
    private final String modelVersion;
    private final List<Entry> files;

    ModelManifest(String modelId, String modelVersion, List<Entry> files) {
        this.modelId = modelId;
        this.modelVersion = modelVersion;
        this.files = Collections.unmodifiableList(new ArrayList<>(files));
    }

    public String getModelId() {
        return modelId;
    }

    public String getModelVersion() {
        return modelVersion;
    }

    public List<Entry> getFiles() {
        return files;
    }

    public Entry findFile(String name) {
        for (Entry entry : files) {
            if (entry.getName().equals(name)) {
                return entry;
            }
        }
        return null;
    }

    public boolean hasFile(String name) {
        return findFile(name) != null;
    }

    @Override
    public String toString() {
        return "ModelManifest{" + modelId + " " + modelVersion + " files=" + files + "}";
    }
}
