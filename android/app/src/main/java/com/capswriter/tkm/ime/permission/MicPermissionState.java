package com.capswriter.tkm.ime.permission;

/**
 * 麦克风权限状态机的纯逻辑部分（不依赖 Android 框架），便于 JVM 单测。
 *
 * 约定：
 *  - 运行时权限**只能**由可见 Activity 请求（{@code PermissionActivity}），
 *    IME 服务本身不弹系统对话框，只读取结果并显示明示状态；
 *  - 拒绝与撤销都要有明示状态，用户不会看到「按了没反应」；
 *  - 任何情况下都**不自动切换到 SpeechRecognizer**：
 *    权限不可用时只提示用户去授予/去设置，不替用户换一条识别通路。
 */
public final class MicPermissionState {

    /** 权限状态。 */
    public enum Status {
        /** 还没问过。 */
        UNKNOWN,
        /** 已授权。 */
        GRANTED,
        /** 用户拒绝了，但还可以再问（系统会再弹一次）。 */
        DENIED,
        /** 用户拒绝且不再询问，只能去系统设置里手动开启。 */
        BLOCKED,
        /** 之前已授权，后来被撤销（系统设置里被关掉/自动重置）。 */
        REVOKED,
    }

    private Status status = Status.UNKNOWN;
    private boolean requestInFlight;

    /** 当前状态。 */
    public Status status() {
        return status;
    }

    /** 是否已授权。 */
    public boolean isGranted() {
        return status == Status.GRANTED;
    }

    /** 是否被永久拒绝（需要引导去系统设置）。 */
    public boolean needsSettings() {
        return status == Status.BLOCKED;
    }

    /** 是否可以再次发起请求（UNKNOWN / DENIED 可以，BLOCKED 只能去设置）。 */
    public boolean canRequestAgain() {
        return status == Status.UNKNOWN || status == Status.DENIED;
    }

    /** 是否有请求正在等待系统回调。 */
    public boolean isRequestInFlight() {
        return requestInFlight;
    }

    /** 发起一次权限请求。 */
    public void onRequestStarted() {
        requestInFlight = true;
    }

    /**
     * 请求结果回调。
     *
     * @param granted     用户是否授予
     * @param canAskAgain 系统是否还允许再弹一次（false = 用户勾了「不再询问」）
     */
    public void onRequestResult(boolean granted, boolean canAskAgain) {
        requestInFlight = false;
        if (granted) {
            status = Status.GRANTED;
        } else if (canAskAgain) {
            status = Status.DENIED;
        } else {
            status = Status.BLOCKED;
        }
    }

    /**
     * 用系统当前实际值对账（进入前台 / 窗口重新显示时调用）。
     *
     * @param grantedNow 系统此刻是否认为已授权
     */
    public void onSystemCheck(boolean grantedNow) {
        requestInFlight = false;
        if (grantedNow) {
            status = Status.GRANTED;
        } else if (status == Status.GRANTED) {
            // 之前是 granted，现在没了 -> 被撤销
            status = Status.REVOKED;
        }
    }

    /** 明示状态文案。 */
    public String label() {
        switch (status) {
            case GRANTED:
                return "麦克风权限已授予";
            case DENIED:
                return "麦克风权限被拒绝";
            case BLOCKED:
                return "麦克风权限被永久拒绝，请在系统设置中开启";
            case REVOKED:
                return "麦克风权限已被撤销，请重新授予";
            case UNKNOWN:
            default:
                return "尚未授予麦克风权限";
        }
    }
}
