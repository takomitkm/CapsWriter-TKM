package com.capswriter.tkm.ime;

import android.content.Intent;
import android.inputmethodservice.InputMethodService;
import android.os.Handler;
import android.os.Looper;
import android.view.View;
import android.view.inputmethod.EditorInfo;
import android.view.inputmethod.InputConnection;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

import com.capswriter.tkm.ime.asr.ModelInstaller;
import com.capswriter.tkm.ime.asr.OfflineAsrEngine;
import com.capswriter.tkm.ime.asr.PcmRecorder;

/**
 * 语音输入法（D1 提交契约 + E 批端侧离线识别）。
 *
 * 两条路径共用同一个 CommitGuard 提交契约（代次/密码框/禁止个性化学习）：
 *  - 「演示提交」：固定文本，验证 commitText 确定性；
 *  - 「本地识别」：PcmRecorder 录 16 kHz PCM → OfflineAsrEngine（sherpa-onnx SenseVoice）
 *    后台识别 → 回到主线程走 commitOnce，最多一次、失败不重试。
 * 录音期间切换编辑器/失焦会取消录音并丢弃迟到的识别结果。
 */
public class VoiceImeService extends InputMethodService {

    private TextView statusView;
    private Button demoButton;
    private Button localButton;
    private Button importButton;

    private final CommitGuard guard = new CommitGuard();
    private final Handler mainHandler = new Handler(Looper.getMainLooper());

    private PcmRecorder recorder;
    private boolean recording;
    private int capturedGeneration;

    private final ModelInstaller.Listener modelListener = (state, detail) ->
            mainHandler.post(() -> {
                if (statusView != null && !recording) {
                    statusView.setText(stateText(state, detail));
                }
            });

    @Override
    public void onCreate() {
        super.onCreate();
        OfflineRuntime.installer(this).addListener(modelListener);
        OfflineRuntime.verifyOnceAsync(this);
    }

    @Override
    public void onDestroy() {
        OfflineRuntime.installer(this).removeListener(modelListener);
        cancelLocalRecording(false);
        OfflineRuntime.releaseEngine();
        super.onDestroy();
    }

    @Override
    public View onCreateInputView() {
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        int pad = (int) (8 * getResources().getDisplayMetrics().density);
        root.setPadding(pad, pad, pad, pad);

        statusView = new TextView(this);
        statusView.setText(stateText(OfflineRuntime.installer(this).getState(),
                OfflineRuntime.installer(this).getDetail()));
        statusView.setTextSize(16);
        root.addView(statusView, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT));

        demoButton = new Button(this);
        demoButton.setText("演示提交");
        root.addView(demoButton, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, dp(72)));
        demoButton.setOnClickListener(v -> submitDemo());

        localButton = new Button(this);
        localButton.setText("本地识别");
        root.addView(localButton, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, dp(96)));
        localButton.setOnClickListener(v -> toggleLocalRecording());

        importButton = new Button(this);
        importButton.setText("导入模型");
        root.addView(importButton, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, dp(56)));
        importButton.setOnClickListener(v -> openModelImport());

        return root;
    }

    private int dp(int value) {
        return (int) (value * getResources().getDisplayMetrics().density);
    }

    private static String stateText(ModelInstaller.State state, String detail) {
        switch (state) {
            case INSTALLED:
                return "模型已就绪：" + detail;
            case VERIFYING:
                return "模型校验中：" + detail;
            case ROLLING_BACK:
                return "模型回滚中：" + detail;
            case NOT_INSTALLED:
            default:
                return "未安装模型：点「导入模型」选择 model.int8.onnx / tokens.txt / manifest";
        }
    }

    @Override
    public void onStartInput(EditorInfo attribute, boolean restarting) {
        super.onStartInput(attribute, restarting);
        guard.startInput();
        if (statusView != null) {
            statusView.setText(stateText(OfflineRuntime.installer(this).getState(),
                    OfflineRuntime.installer(this).getDetail()));
        }
    }

    @Override
    public void onFinishInput() {
        cancelLocalRecording(true);
        guard.finishInput();
        super.onFinishInput();
    }

    @Override
    public void onFinishInputView(boolean finishingInput) {
        cancelLocalRecording(true);
        guard.finishInput();
        super.onFinishInputView(finishingInput);
    }

    private void openModelImport() {
        Intent intent = new Intent(this, ModelImportActivity.class);
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        startActivity(intent);
    }

    private void toggleLocalRecording() {
        if (recording) {
            stopLocalRecording();
        } else {
            startLocalRecording();
        }
    }

    private void startLocalRecording() {
        ModelInstaller installer = OfflineRuntime.installer(this);
        if (installer.getState() != ModelInstaller.State.INSTALLED) {
            statusView.setText(stateText(installer.getState(), installer.getDetail()));
            return;
        }
        if (!PcmRecorder.hasRecordPermission(this)) {
            statusView.setText("未授予麦克风权限：请先在宿主页授权（adb shell pm grant "
                    + getPackageName() + " android.permission.RECORD_AUDIO）");
            return;
        }
        if (recorder == null) {
            recorder = new PcmRecorder(this);
        }
        if (!recorder.start()) {
            statusView.setText("录音失败：" + recorder.getLastError());
            return;
        }
        recording = true;
        // 捕获开始录音时的输入代次：录音期间切换编辑器/失焦则结果作废
        capturedGeneration = guard.currentGeneration();
        localButton.setText("结束并识别");
        statusView.setText("录音中…再点一次结束");
    }

    private void stopLocalRecording() {
        recording = false;
        localButton.setText("本地识别");
        float[] pcm = recorder != null ? recorder.stop() : new float[0];
        if (pcm.length < PcmRecorder.SAMPLE_RATE / 4) {
            statusView.setText("录音太短（不足 0.25 秒）");
            return;
        }
        statusView.setText("识别中…");
        final int generation = capturedGeneration;
        OfflineRuntime.engine().submit(
                OfflineRuntime.installer(this).getActiveModelDir(),
                pcm,
                PcmRecorder.SAMPLE_RATE,
                new OfflineAsrEngine.Callback() {
                    @Override
                    public void onResult(String text) {
                        mainHandler.post(() -> {
                            if (text == null || text.isEmpty()) {
                                statusView.setText("未识别到语音");
                            } else {
                                commitOnce(text, generation);
                            }
                        });
                    }

                    @Override
                    public void onError(String message) {
                        mainHandler.post(() -> statusView.setText("识别失败：" + message));
                    }
                });
    }

    /** 取消录音并让在途识别结果失效；updateUi=false 用于销毁阶段。 */
    private void cancelLocalRecording(boolean updateUi) {
        if (recording) {
            recording = false;
            if (recorder != null) {
                recorder.cancel();
            }
            if (updateUi && localButton != null) {
                localButton.setText("本地识别");
            }
        }
        OfflineRuntime.cancelEngine();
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
