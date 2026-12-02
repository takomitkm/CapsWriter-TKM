package com.capswriter.tkm.ime;

/**
 * 提交守卫的纯逻辑部分，与 Android 框架解耦，便于 JVM 单测做确定性竞态注入。
 *
 * 语义：
 *  - 代次：每次 startInput 递增，finish/hide 后旧代次的提交一律拒绝；
 *  - 密码框 / 禁止个性化学习：拒绝提交；
 *  - 一次提交：调用方负责保证 commitText 只调用一次，本类只做准入判断。
 */
public final class CommitGuard {

    private int generation = 0;
    private boolean active = false;

    /** 进入新编辑器会话，代次递增。返回新代次。 */
    public int startInput() {
        active = true;
        return ++generation;
    }

    /** 结束当前编辑器会话，代次递增使旧提交失效。 */
    public void finishInput() {
        active = false;
        ++generation;
    }

    /** 当前代次（供调用方捕获点击时的代次）。 */
    public int currentGeneration() {
        return generation;
    }

    /** 是否处于活动会话。 */
    public boolean isActive() {
        return active;
    }

    /**
     * 判断一次提交是否允许。
     *
     * @param capturedGeneration 捕获提交意图时的代次
     * @param inputType          EditorInfo.inputType（0 表示未知/非文本）
     * @param noPersonalizedLearning EditorInfo 是否带 IME_FLAG_NO_PERSONALIZED_LEARNING
     */
    public boolean allowCommit(int capturedGeneration, int inputType, boolean noPersonalizedLearning) {
        if (!active || capturedGeneration != generation) {
            return false;
        }
        if (isPassword(inputType)) {
            return false;
        }
        return !noPersonalizedLearning;
    }

    /** 密码类输入类型判定（与 Android InputType 常量值一致，避免单测依赖框架）。 */
    static boolean isPassword(int inputType) {
        int typeClass = inputType & 0x0000000f;      // TYPE_MASK_CLASS
        int variation = inputType & 0x00000ff0;      // TYPE_MASK_VARIATION
        if (typeClass != 0x00000001) {               // TYPE_CLASS_TEXT
            return false;
        }
        return variation == 0x00000080              // TYPE_TEXT_VARIATION_PASSWORD
                || variation == 0x00000090          // TYPE_TEXT_VARIATION_VISIBLE_PASSWORD
                || variation == 0x000000e0;         // TYPE_TEXT_VARIATION_WEB_PASSWORD
    }
}
