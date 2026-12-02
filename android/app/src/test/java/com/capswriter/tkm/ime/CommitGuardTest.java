package com.capswriter.tkm.ime;

import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

/**
 * CommitGuard 确定性单测：覆盖代次失效竞态、密码框、禁止个性化学习。
 * 这些用例在 JVM 上跑，不依赖真机，可进 CI。
 */
public class CommitGuardTest {

    // Android InputType 常量值（避免单测依赖 android.jar）
    private static final int CLASS_TEXT = 0x00000001;
    private static final int VAR_NORMAL = 0x00000000;
    private static final int VAR_PASSWORD = 0x00000080;
    private static final int VAR_VISIBLE_PASSWORD = 0x00000090;
    private static final int VAR_WEB_PASSWORD = 0x000000e0;

    private static int text(int variation) {
        return CLASS_TEXT | variation;
    }

    @Test
    public void normalCommitAllowed() {
        CommitGuard g = new CommitGuard();
        int gen = g.startInput();
        assertTrue(g.allowCommit(gen, text(VAR_NORMAL), false));
    }

    @Test
    public void commitBeforeStartRejected() {
        CommitGuard g = new CommitGuard();
        assertFalse(g.allowCommit(0, text(VAR_NORMAL), false));
    }

    @Test
    public void staleGenerationRejected() {
        CommitGuard g = new CommitGuard();
        int gen1 = g.startInput();
        // 模拟：点击瞬间捕获 gen1，但提交前编辑器已切换（startInput 再次调用）
        g.startInput();
        assertFalse("旧代次的提交必须被拒绝", g.allowCommit(gen1, text(VAR_NORMAL), false));
    }

    @Test
    public void finishInputInvalidatesInFlight() {
        CommitGuard g = new CommitGuard();
        int gen = g.startInput();
        // 模拟：点击后、提交前，输入会话结束（失焦/隐藏/锁屏）
        g.finishInput();
        assertFalse("会话结束后旧提交必须被拒绝", g.allowCommit(gen, text(VAR_NORMAL), false));
    }

    @Test
    public void passwordRejected() {
        CommitGuard g = new CommitGuard();
        int gen = g.startInput();
        assertFalse(g.allowCommit(gen, text(VAR_PASSWORD), false));
        assertFalse(g.allowCommit(gen, text(VAR_VISIBLE_PASSWORD), false));
        assertFalse(g.allowCommit(gen, text(VAR_WEB_PASSWORD), false));
    }

    @Test
    public void noPersonalizedLearningRejected() {
        CommitGuard g = new CommitGuard();
        int gen = g.startInput();
        assertFalse(g.allowCommit(gen, text(VAR_NORMAL), true));
    }

    @Test
    public void nonTextClassNotTreatedAsPassword() {
        CommitGuard g = new CommitGuard();
        int gen = g.startInput();
        // 数字类输入（class=NUMBER=0x2）不是密码，允许
        assertTrue(g.allowCommit(gen, 0x00000002, false));
    }

    @Test
    public void invalidatePendingRejectsInFlightCommit() {
        CommitGuard g = new CommitGuard();
        int gen = g.startInput();
        // 模拟：点击瞬间捕获 gen，随后窗口隐藏 / 权限被撤销 / 触摸取消
        g.invalidatePending();
        assertFalse("失效后的提交必须被拒绝", g.allowCommit(gen, text(VAR_NORMAL), false));
    }

    @Test
    public void invalidatePendingKeepsSessionUsable() {
        CommitGuard g = new CommitGuard();
        g.startInput();
        g.invalidatePending();
        // 输入会话还在：新的点击应当仍然可以提交
        assertTrue(g.isActive());
        int fresh = g.currentGeneration();
        assertTrue(g.allowCommit(fresh, text(VAR_NORMAL), false));
    }

    @Test
    public void invalidatePendingStillBlocksPassword() {
        CommitGuard g = new CommitGuard();
        g.startInput();
        g.invalidatePending();
        int fresh = g.currentGeneration();
        assertFalse(g.allowCommit(fresh, text(VAR_PASSWORD), false));
        assertFalse(g.allowCommit(fresh, text(VAR_NORMAL), true));
    }
}
