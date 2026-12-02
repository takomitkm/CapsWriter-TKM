package com.capswriter.tkm.ime.permission;

import android.Manifest;
import android.content.Context;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;

/**
 * 麦克风权限状态的持久化（Android 侧胶水层）。
 *
 * 记录三件事，够 IME 判断「明示状态」：
 *  - 系统当前是否授予（{@code checkSelfPermission}，权威来源）；
 *  - 上一次用户的选择结果（授予 / 拒绝 / 永久拒绝）；
 *  - 之前是否授予过（用于识别「被撤销」）。
 *
 * 纯逻辑部分在 {@link MicPermissionState}，有 JVM 单测。
 */
public final class PermissionStore {

    private static final String PREFS = "capswriter_permission";
    private static final String KEY_OUTCOME = "last_outcome";      // granted / denied / blocked
    private static final String KEY_WAS_GRANTED = "was_granted";

    public static final String OUTCOME_GRANTED = "granted";
    public static final String OUTCOME_DENIED = "denied";
    public static final String OUTCOME_BLOCKED = "blocked";

    private PermissionStore() {
    }

    private static SharedPreferences prefs(Context context) {
        return context.getApplicationContext().getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    /** 系统当前是否授予录音权限。 */
    public static boolean isGranted(Context context) {
        return context.checkSelfPermission(Manifest.permission.RECORD_AUDIO)
                == PackageManager.PERMISSION_GRANTED;
    }

    /** 记录一次请求结果。 */
    public static void recordOutcome(Context context, boolean granted, boolean canAskAgain) {
        SharedPreferences.Editor editor = prefs(context).edit();
        if (granted) {
            editor.putString(KEY_OUTCOME, OUTCOME_GRANTED);
            editor.putBoolean(KEY_WAS_GRANTED, true);
        } else {
            editor.putString(KEY_OUTCOME, canAskAgain ? OUTCOME_DENIED : OUTCOME_BLOCKED);
        }
        editor.apply();
    }

    /** 上一次请求结果；没有记录过时返回空串。 */
    public static String lastOutcome(Context context) {
        return prefs(context).getString(KEY_OUTCOME, "");
    }

    /** 之前是否授予过（用于识别「被撤销」）。 */
    public static boolean wasGrantedBefore(Context context) {
        return prefs(context).getBoolean(KEY_WAS_GRANTED, false);
    }
}
