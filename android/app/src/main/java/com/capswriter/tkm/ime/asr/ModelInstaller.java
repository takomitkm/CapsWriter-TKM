package com.capswriter.tkm.ime.asr;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.AtomicMoveNotSupportedException;
import java.nio.file.FileVisitResult;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.SimpleFileVisitor;
import java.nio.file.StandardCopyOption;
import java.nio.file.attribute.BasicFileAttributes;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.regex.Pattern;

/**
 * 离线模型安装器（纯 Java 逻辑，可用 JVM 单测）。
 *
 * 目录布局（全部位于 app-private 的 noBackupFilesDir 下）：
 * <pre>
 *   offline-models/sensevoice-int8/
 *     versions/&lt;versionKey&gt;/model.int8.onnx
 *     versions/&lt;versionKey&gt;/tokens.txt
 *     versions/&lt;versionKey&gt;/model-manifest.json
 *     versions/&lt;versionKey&gt;/model-manifest.sig
 *     staging/&lt;uuid&gt;/...      安装中的临时目录
 *     current                  当前版本 key（纯文本，原子替换）
 *     previous                 上一个可用版本 key（回滚用）
 * </pre>
 *
 * 安装保证：
 *  - 先校验签名清单，再逐文件流式 SHA256 比对；
 *  - 全部校验通过后才把 staging 原子移动进 versions/，再原子切换 current；
 *  - 任何一步失败都清理 staging，current 保持原值（失败保留上次版本）；
 *  - 启动时 refresh() 校验当前版本，损坏则回滚到 previous。
 */
public final class ModelInstaller {

    public enum State {
        /** 未安装（或模型损坏且无可用回滚版本）。 */
        NOT_INSTALLED,
        /** 正在校验清单/文件。 */
        VERIFYING,
        /** 已安装且当前版本通过校验。 */
        INSTALLED,
        /** 当前版本损坏，正在回滚到上一个版本。 */
        ROLLING_BACK
    }

    /** 文件来源抽象：Android 侧由 SAF 实现，单测用内存实现。 */
    public interface Source {
        /** 可用的文件名集合（不含路径）。 */
        Set<String> list() throws IOException;

        /** 按名字打开文件流。 */
        InputStream open(String name) throws IOException;
    }

    public interface Listener {
        void onStateChanged(State state, String detail);
    }

    private static final Pattern VERSION_KEY = Pattern.compile("^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$");
    private static final int COPY_BUFFER = 64 * 1024;

    private final File baseDir;
    private final File versionsDir;
    private final File stagingDir;
    private final ModelManifestVerifier verifier;
    private final Object operationLock = new Object();
    private final Object stateLock = new Object();
    private final CopyOnWriteArrayList<Listener> listeners = new CopyOnWriteArrayList<>();

    private volatile State state = State.NOT_INSTALLED;
    private volatile String detail = "未安装";
    private volatile String activeVersion;

    public ModelInstaller(File baseDir, ModelManifestVerifier verifier) {
        if (baseDir == null) {
            throw new IllegalArgumentException("baseDir null");
        }
        this.baseDir = baseDir;
        this.versionsDir = new File(baseDir, "versions");
        this.stagingDir = new File(baseDir, "staging");
        this.verifier = verifier;
    }

    public File getBaseDir() {
        return baseDir;
    }

    public State getState() {
        return state;
    }

    public String getDetail() {
        return detail;
    }

    public String getActiveVersion() {
        return activeVersion;
    }

    /** 当前已安装模型目录；未安装/校验失败时为 null。 */
    public File getActiveModelDir() {
        String version = activeVersion;
        if (state != State.INSTALLED || version == null) {
            return null;
        }
        return versionDir(version);
    }

    public void addListener(Listener listener) {
        if (listener != null) {
            listeners.add(listener);
        }
    }

    public void removeListener(Listener listener) {
        listeners.remove(listener);
    }

    /**
     * 启动时调用：校验 current 指向的版本，损坏则回滚 previous。
     * 会读取并哈希全部模型文件（约 228 MiB），必须在后台线程调用。
     */
    public void refresh() {
        synchronized (operationLock) {
            String current = readPointer("current");
            if (current == null) {
                activeVersion = null;
                setState(State.NOT_INSTALLED, "未安装");
                return;
            }
            setState(State.VERIFYING, "校验已安装模型");
            String error = verifyVersion(current);
            if (error == null) {
                activeVersion = current;
                setState(State.INSTALLED, "已安装 " + current);
                return;
            }
            setState(State.ROLLING_BACK, "当前版本损坏，尝试回滚: " + error);
            if (rollbackLocked(current)) {
                return;
            }
            activeVersion = null;
            setState(State.NOT_INSTALLED, "模型损坏且无可用回滚版本: " + error);
        }
    }

    /** 显式回滚到 previous；成功返回 true。 */
    public boolean rollback() {
        synchronized (operationLock) {
            String current = readPointer("current");
            if (current == null) {
                activeVersion = null;
                setState(State.NOT_INSTALLED, "未安装，无法回滚");
                return false;
            }
            setState(State.ROLLING_BACK, "回滚中");
            if (rollbackLocked(current)) {
                return true;
            }
            setState(State.NOT_INSTALLED, "无可用回滚版本");
            return false;
        }
    }

    private boolean rollbackLocked(String failedCurrent) {
        String previous = readPointer("previous");
        if (previous == null || previous.equals(failedCurrent)) {
            return false;
        }
        String error = verifyVersion(previous);
        if (error != null) {
            return false;
        }
        try {
            writePointerAtomic("current", previous);
        } catch (IOException e) {
            return false;
        }
        deletePointer("previous");
        activeVersion = previous;
        setState(State.INSTALLED, "已回滚到 " + previous);
        return true;
    }

    /**
     * 从来源安装一个模型版本。阻塞调用（读盘 + 哈希 228 MiB），必须在后台线程执行。
     *
     * @return true 表示安装并切换成功；false 表示失败且保留原有版本。
     */
    public boolean install(Source source) {
        if (source == null) {
            throw new IllegalArgumentException("source null");
        }
        synchronized (operationLock) {
            boolean hadInstalled = state == State.INSTALLED && activeVersion != null;
            String previousVersion = activeVersion;
            File staging = new File(stagingDir, UUID.randomUUID().toString());
            try {
                setState(State.VERIFYING, "校验清单签名");
                byte[] manifestBytes = readLimited(source.open(ModelManifest.MANIFEST_FILE_NAME),
                        ModelManifestVerifier.MAX_MANIFEST_BYTES, "清单");
                byte[] signatureBytes = readLimited(source.open(ModelManifest.SIGNATURE_FILE_NAME),
                        ModelManifestVerifier.MAX_SIGNATURE_BYTES, "签名");
                ModelManifest manifest = verifier.verify(manifestBytes, signatureBytes);

                Set<String> available = source.list();
                for (ModelManifest.Entry entry : manifest.getFiles()) {
                    if (!available.contains(entry.getName())) {
                        throw new IOException("缺少模型文件: " + entry.getName());
                    }
                }

                ensureDir(staging);
                for (ModelManifest.Entry entry : manifest.getFiles()) {
                    copyAndVerify(source.open(entry.getName()), new File(staging, entry.getName()), entry);
                }
                writeFile(new File(staging, ModelManifest.MANIFEST_FILE_NAME), manifestBytes);
                writeFile(new File(staging, ModelManifest.SIGNATURE_FILE_NAME), signatureBytes);

                String versionKey = versionKey(manifest, manifestBytes);
                promote(staging, versionKey);
                switchTo(versionKey);

                activeVersion = versionKey;
                setState(State.INSTALLED, "已安装 " + versionKey);
                return true;
            } catch (Exception e) {
                deleteRecursively(staging);
                String message = e.getMessage() != null ? e.getMessage() : e.getClass().getSimpleName();
                if (hadInstalled) {
                    activeVersion = previousVersion;
                    setState(State.INSTALLED, "安装失败，保留上一版本: " + message);
                } else {
                    activeVersion = null;
                    setState(State.NOT_INSTALLED, "安装失败: " + message);
                }
                return false;
            }
        }
    }

    private String versionKey(ModelManifest manifest, byte[] manifestBytes) {
        String hash = Sha256.ofBytes(manifestBytes);
        return manifest.getModelVersion() + "-" + hash.substring(0, 12);
    }

    private void promote(File staging, String versionKey) throws IOException {
        ensureDir(versionsDir);
        File target = versionDir(versionKey);
        if (target.exists()) {
            String error = verifyVersion(versionKey);
            if (error == null) {
                deleteRecursively(staging);
                return;
            }
            File bad = new File(versionsDir, versionKey + ".bad-" + System.currentTimeMillis());
            moveAtomic(target, bad);
        }
        moveAtomic(staging, target);
    }

    private void switchTo(String versionKey) throws IOException {
        String current = readPointer("current");
        if (current != null && !current.equals(versionKey)) {
            writePointerAtomic("previous", current);
        }
        writePointerAtomic("current", versionKey);
    }

    /**
     * 校验一个版本目录：签名清单 + 每个文件的 size/SHA256 + 不允许符号链接/额外文件。
     *
     * @return null 表示通过，否则是失败原因
     */
    private String verifyVersion(String versionKey) {
        if (!VERSION_KEY.matcher(versionKey).matches() || versionKey.contains("..")) {
            return "非法版本目录名";
        }
        File dir = versionDir(versionKey);
        if (!dir.isDirectory()) {
            return "版本目录不存在";
        }
        try {
            if (!isWithin(versionsDir, dir)) {
                return "版本目录越界";
            }
            Path dirPath = dir.toPath();
            if (Files.isSymbolicLink(dirPath)) {
                return "版本目录是符号链接";
            }
            byte[] manifestBytes = readFileLimited(new File(dir, ModelManifest.MANIFEST_FILE_NAME),
                    ModelManifestVerifier.MAX_MANIFEST_BYTES, "清单");
            byte[] signatureBytes = readFileLimited(new File(dir, ModelManifest.SIGNATURE_FILE_NAME),
                    ModelManifestVerifier.MAX_SIGNATURE_BYTES, "签名");
            ModelManifest manifest = verifier.verify(manifestBytes, signatureBytes);

            Set<String> allowed = new HashSet<>();
            allowed.add(ModelManifest.MANIFEST_FILE_NAME);
            allowed.add(ModelManifest.SIGNATURE_FILE_NAME);
            List<String> names = new ArrayList<>();
            for (ModelManifest.Entry entry : manifest.getFiles()) {
                allowed.add(entry.getName());
                names.add(entry.getName());
            }
            File[] children = dir.listFiles();
            if (children == null) {
                return "版本目录不可读";
            }
            for (File child : children) {
                if (Files.isSymbolicLink(child.toPath())) {
                    return "版本目录包含符号链接: " + child.getName();
                }
                if (!child.isFile()) {
                    return "版本目录包含非普通文件: " + child.getName();
                }
                if (!allowed.contains(child.getName())) {
                    return "版本目录包含未声明文件: " + child.getName();
                }
            }
            for (String name : names) {
                ModelManifest.Entry entry = manifest.findFile(name);
                File file = new File(dir, name);
                if (!file.isFile()) {
                    return "缺少文件: " + name;
                }
                if (file.length() != entry.getSize()) {
                    return "文件大小不符: " + name;
                }
                if (!Sha256.constantTimeEqualsHex(entry.getSha256(), Sha256.ofFile(file))) {
                    return "文件 SHA256 不符: " + name;
                }
            }
            return null;
        } catch (Exception e) {
            return e.getMessage() != null ? e.getMessage() : e.getClass().getSimpleName();
        }
    }

    private void copyAndVerify(InputStream in, File destination, ModelManifest.Entry entry) throws IOException {
        if (!ModelManifestVerifier.isSafeFileName(destination.getName())) {
            throw new IOException("不安全的文件名: " + destination.getName());
        }
        MessageDigest digest;
        try {
            digest = MessageDigest.getInstance("SHA-256");
        } catch (java.security.NoSuchAlgorithmException e) {
            throw new IOException("SHA-256 unavailable", e);
        }
        long total = 0;
        try (InputStream input = in; OutputStream output = new FileOutputStream(destination)) {
            byte[] buffer = new byte[COPY_BUFFER];
            int read;
            while ((read = input.read(buffer)) != -1) {
                output.write(buffer, 0, read);
                digest.update(buffer, 0, read);
                total += read;
                if (total > entry.getSize()) {
                    throw new IOException("文件超过清单大小: " + entry.getName());
                }
            }
        }
        if (total != entry.getSize()) {
            throw new IOException("文件大小不符: " + entry.getName());
        }
        String actual = toHex(digest.digest());
        if (!Sha256.constantTimeEqualsHex(entry.getSha256(), actual)) {
            throw new IOException("文件 SHA256 不符: " + entry.getName());
        }
    }

    private File versionDir(String versionKey) {
        return new File(versionsDir, versionKey);
    }

    private String readPointer(String name) {
        File file = new File(baseDir, name);
        if (!file.isFile()) {
            return null;
        }
        try {
            byte[] bytes = readFileLimited(file, 512, name);
            String value = new String(bytes, StandardCharsets.UTF_8).trim();
            if (value.isEmpty() || !VERSION_KEY.matcher(value).matches() || value.contains("..")) {
                return null;
            }
            return value;
        } catch (IOException e) {
            return null;
        }
    }

    private void writePointerAtomic(String name, String value) throws IOException {
        ensureDir(baseDir);
        File tmp = new File(baseDir, "." + name + ".tmp-" + UUID.randomUUID());
        try (FileOutputStream out = new FileOutputStream(tmp)) {
            out.write(value.getBytes(StandardCharsets.UTF_8));
            out.getFD().sync();
        }
        moveAtomic(tmp, new File(baseDir, name));
    }

    private void deletePointer(String name) {
        File file = new File(baseDir, name);
        if (file.exists()) {
            // 指针文件是安装器自有元数据，删除失败不影响安全（下次 rollback 会再校验）。
            //noinspection ResultOfMethodCallIgnored
            file.delete();
        }
    }

    private static byte[] readLimited(InputStream in, int maxBytes, String what) throws IOException {
        try (InputStream input = in) {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] buffer = new byte[8192];
            int read;
            while ((read = input.read(buffer)) != -1) {
                out.write(buffer, 0, read);
                if (out.size() > maxBytes) {
                    throw new IOException(what + "过大");
                }
            }
            return out.toByteArray();
        }
    }

    private static byte[] readFileLimited(File file, int maxBytes, String what) throws IOException {
        if (!file.isFile()) {
            throw new IOException("缺少" + what);
        }
        if (file.length() > maxBytes) {
            throw new IOException(what + "过大");
        }
        return readLimited(new FileInputStream(file), maxBytes, what);
    }

    private static void writeFile(File file, byte[] data) throws IOException {
        try (FileOutputStream out = new FileOutputStream(file)) {
            out.write(data);
            out.getFD().sync();
        }
    }

    private static void ensureDir(File dir) throws IOException {
        if (!dir.isDirectory() && !dir.mkdirs()) {
            throw new IOException("无法创建目录: " + dir);
        }
    }

    private static void moveAtomic(File source, File target) throws IOException {
        try {
            Files.move(source.toPath(), target.toPath(), StandardCopyOption.ATOMIC_MOVE);
        } catch (AtomicMoveNotSupportedException e) {
            Files.move(source.toPath(), target.toPath());
        }
    }

    private static boolean isWithin(File parent, File child) throws IOException {
        String parentPath = parent.getCanonicalPath();
        String childPath = child.getCanonicalPath();
        return childPath.equals(parentPath) || childPath.startsWith(parentPath + File.separator);
    }

    private static void deleteRecursively(File file) {
        if (file == null || !file.exists()) {
            return;
        }
        try {
            Files.walkFileTree(file.toPath(), new SimpleFileVisitor<Path>() {
                @Override
                public FileVisitResult visitFile(Path path, BasicFileAttributes attrs) throws IOException {
                    Files.deleteIfExists(path);
                    return FileVisitResult.CONTINUE;
                }

                @Override
                public FileVisitResult postVisitDirectory(Path dir, IOException exc) throws IOException {
                    Files.deleteIfExists(dir);
                    return FileVisitResult.CONTINUE;
                }
            });
        } catch (IOException ignored) {
            // 清理失败不影响主流程；staging 目录下次安装会重新创建。
        }
    }

    private static String toHex(byte[] bytes) {
        char[] hex = "0123456789abcdef".toCharArray();
        char[] out = new char[bytes.length * 2];
        for (int i = 0; i < bytes.length; i++) {
            int value = bytes[i] & 0xff;
            out[i * 2] = hex[value >>> 4];
            out[i * 2 + 1] = hex[value & 0x0f];
        }
        return new String(out);
    }

    private void setState(State newState, String newDetail) {
        synchronized (stateLock) {
            state = newState;
            detail = newDetail;
        }
        for (Listener listener : listeners) {
            try {
                listener.onStateChanged(newState, newDetail);
            } catch (RuntimeException ignored) {
                // 监听器异常不能破坏安装流程
            }
        }
    }
}
