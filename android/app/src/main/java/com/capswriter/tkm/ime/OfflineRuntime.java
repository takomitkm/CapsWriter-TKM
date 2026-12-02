package com.capswriter.tkm.ime;

import android.content.Context;

import com.capswriter.tkm.ime.asr.ModelInstaller;
import com.capswriter.tkm.ime.asr.ModelManifestVerifier;
import com.capswriter.tkm.ime.asr.OfflineAsrEngine;

import java.io.File;

/**
 * 进程内单例：模型安装器与离线识别引擎共享同一份状态。
 *
 * 模型安装在 app-private 的 noBackupFilesDir（不进系统备份、其他应用不可读），
 * 与 APK 分离，卸载即清除。
 */
public final class OfflineRuntime {

    private static final Object LOCK = new Object();
    private static ModelInstaller installer;
    private static OfflineAsrEngine engine;
    private static boolean verificationStarted;

    private OfflineRuntime() {
    }

    /**
     * 每个进程只做一次启动校验（读 228 MiB 模型算 SHA256 很重，必须在后台）。
     * 校验结果通过 ModelInstaller 的监听器广播。
     */
    public static void verifyOnceAsync(Context context) {
        synchronized (LOCK) {
            if (verificationStarted) {
                return;
            }
            verificationStarted = true;
        }
        Context app = context.getApplicationContext();
        Thread thread = new Thread(() -> installer(app).refresh(), "model-verify");
        thread.setDaemon(true);
        thread.start();
    }

    public static ModelInstaller installer(Context context) {
        synchronized (LOCK) {
            if (installer == null) {
                Context app = context.getApplicationContext();
                File base = new File(app.getNoBackupFilesDir(), "offline-models/sensevoice-int8");
                installer = new ModelInstaller(base, ModelManifestVerifier.forSenseVoice());
            }
            return installer;
        }
    }

    public static OfflineAsrEngine engine() {
        synchronized (LOCK) {
            if (engine == null) {
                engine = new OfflineAsrEngine();
            }
            return engine;
        }
    }

    public static void releaseEngine() {
        synchronized (LOCK) {
            if (engine != null) {
                engine.release();
                engine = null;
            }
        }
    }

    /** 取消当前识别请求（引擎未创建时无操作）。 */
    public static void cancelEngine() {
        synchronized (LOCK) {
            if (engine != null) {
                engine.cancelPending();
            }
        }
    }
}
