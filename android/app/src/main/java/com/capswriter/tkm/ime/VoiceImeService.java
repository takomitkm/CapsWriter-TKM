package com.capswriter.tkm.ime;

import android.inputmethodservice.InputMethodService;
import android.view.View;
import android.view.inputmethod.EditorInfo;
import android.view.inputmethod.InputConnection;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

/**
 * D1 最小语音输入法。
 *
 * 本版不接识别后端，只验证「输入法可见 + 一次提交 + 会话失效守卫」的确定性流程：
 *  - 按「演示」按钮提交一段固定文本，走真实 commitText 路径；
 *  - 提交前经 CommitGuard 校验代次/密码/禁止个性化学习，失效则只预览、不提交；
 *  - 每次提交最多一次，失败不自动重试，避免重复上屏。
 * 识别后端（LAN v2 / 端侧）在 D2/E 接入，复用同一 commit 契约。
 */
public class VoiceImeService extends InputMethodService {

    private TextView statusView;
    private Button demoButton;

    // 提交守卫（代次/密码/禁止个性化学习）。纯逻辑部分在 CommitGuard，单测覆盖。
    private final CommitGuard guard = new CommitGuard();

    @Override
    public View onCreateInputView() {
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        int pad = (int) (8 * getResources().getDisplayMetrics().density);
        root.setPadding(pad, pad, pad, pad);

        statusView = new TextView(this);
        statusView.setText(R.string.ime_hint);
        statusView.setTextSize(16);
        root.addView(statusView, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT));

        // 固定高度的大按钮，确保在 IME 面板内始终可点击（不依赖 weight 的父高度）
        demoButton = new Button(this);
        demoButton.setText("演示提交");
        int btnH = (int) (120 * getResources().getDisplayMetrics().density);
        root.addView(demoButton, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, btnH));
        demoButton.setOnClickListener(v -> submitDemo());

        return root;
    }

    @Override
    public void onStartInput(EditorInfo attribute, boolean restarting) {
        super.onStartInput(attribute, restarting);
        guard.startInput();
        if (statusView != null) {
            statusView.setText(R.string.ime_hint);
        }
    }

    @Override
    public void onFinishInput() {
        guard.finishInput();
        super.onFinishInput();
    }

    @Override
    public void onFinishInputView(boolean finishingInput) {
        guard.finishInput();
        super.onFinishInputView(finishingInput);
    }

    /**
     * 提交文本：主线程、一次、校验返回值。
     * 返回 true 表示 InputConnection 接受了这次提交。
     */
    private boolean commitOnce(String text, int generation) {
        if (text == null || text.isEmpty()) {
            return false;
        }
        EditorInfo info = getCurrentInputEditorInfo();
        boolean noPersonalized = info != null
                && (info.imeOptions & EditorInfo.IME_FLAG_NO_PERSONALIZED_LEARNING) != 0;
        int inputType = info != null ? info.inputType : 0;
        if (!guard.allowCommit(generation, inputType, noPersonalized)) {
            if (statusView != null) {
                statusView.setText("已失效，仅预览：" + text);
            }
            return false;
        }
        InputConnection ic = getCurrentInputConnection();
        if (ic == null) {
            if (statusView != null) {
                statusView.setText("无输入连接，仅预览：" + text);
            }
            return false;
        }
        boolean ok = ic.commitText(text, 1);
        android.util.Log.i("CapsWriterIME", "commit generation=" + generation
                + " ok=" + ok + " text=" + text);
        if (statusView != null) {
            statusView.setText(ok ? ("已提交：" + text) : ("提交失败，仅预览：" + text));
        }
        return ok;
    }

    private void submitDemo() {
        // 捕获点击时的代次；提交时若编辑器已切换/失焦则被 CommitGuard 拒绝
        int generation = guard.currentGeneration();
        commitOnce("测试语音输入", generation);
    }
}
