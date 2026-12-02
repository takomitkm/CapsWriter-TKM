package com.capswriter.tkm.ime.audio;

import java.io.File;
import java.io.IOException;

/**
 * 音频落盘路径的纯逻辑部分（不依赖 Android 框架），便于 JVM 单测。
 *
 * D1 的原则：**音频默认只留在内存里**，不写共享目录。
 * 若将来需要调试落盘（可选、默认关闭），只能落在应用私有目录
 * （Context.getFilesDir()）内部，且不允许通过 {@code ..} 或符号链接逃逸出去。
 */
public final class AudioPathPolicy {

    private AudioPathPolicy() {
    }

    /**
     * 判断 target 是否位于 appFilesDir 内部。
     *
     * 规则：
     *  - 两侧都取规范路径（解析 {@code .} / {@code ..} / 符号链接）；
     *  - target 必须以 appFilesDir + 分隔符开头（即在目录内部，不是目录本身）；
     *  - 任一路径无法解析时返回 false（fail closed）。
     */
    public static boolean isAppPrivatePath(File appFilesDir, File target) {
        if (appFilesDir == null || target == null) {
            return false;
        }
        String base = canonical(appFilesDir);
        String path = canonical(target);
        if (base == null || path == null) {
            return false;
        }
        if (base.isEmpty()) {
            return false;
        }
        String prefix = base.endsWith(File.separator) ? base : base + File.separator;
        return path.startsWith(prefix) && path.length() > prefix.length();
    }

    /**
     * 判断该路径是否落在「共享/外部」存储里（不可用于音频落盘）。
     * 纯字符串判断，不依赖 Environment，便于 JVM 单测。
     */
    public static boolean isSharedStoragePath(String absolutePath) {
        if (absolutePath == null) {
            return false;
        }
        String p = absolutePath.replace('\\', '/').toLowerCase();
        return p.startsWith("/sdcard/")
                || p.startsWith("/storage/")
                || p.startsWith("/mnt/sdcard")
                || p.startsWith("/mnt/user/")
                || p.startsWith("/media/");
    }

    private static String canonical(File f) {
        try {
            return f.getCanonicalPath();
        } catch (IOException e) {
            return null;
        }
    }
}
