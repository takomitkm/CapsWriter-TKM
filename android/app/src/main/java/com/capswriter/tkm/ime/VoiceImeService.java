package com.capswriter.tkm.ime;

import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.util.HashMap;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

import android.content.Intent;
import android.inputmethodservice.InputMethodService;
import android.os.Handler;
import android.os.Looper;
import android.util.Log;
import android.view.MotionEvent;
import android.view.View;
import android.view.inputmethod.EditorInfo;
import android.view.inputmethod.InputConnection;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

import com.capswriter.tkm.ime.asr.ServerConfig;
import com.capswriter.tkm.ime.asr.ServerConfigStore;
import com.capswriter.tkm.ime.audio.AudioAccumulator;
import com.capswriter.tkm.ime.audio.AudioCapture;
import com.capswriter.tkm.ime.audio.AudioPathPolicy;
import com.capswriter.tkm.ime.audio.AudioQuality;
import com.capswriter.tkm.ime.net.SocketManager;
import com.capswriter.tkm.ime.net.V2Protocol;
import com.capswriter.tkm.ime.permission.MicPermissionState;
import com.capswriter.tkm.ime.permission.PermissionActivity;
import com.capswriter.tkm.ime.permission.PermissionStore;

/**
 * D1 语音输入法：录音 + LAN v2 识别。
 *
 * 交互契约：
 *  - **按住说话**：只有「IME 可见 + 焦点有效 + 用户明确按住」三者同时成立
 *    才会启动 {@link AudioCapture}；松手结束并送识别；
 *  - **会话失效**：onStartInput / onFinishInput / 窗口隐藏 / 权限被撤销 /
 *    触摸 ACTION_CANCEL 都会立刻停录音、取消服务端任务、丢弃迟到的识别文本。
 *    失效判定复用 {@link CommitGuard} 的代次机制（{@link CommitGuard#invalidatePending()}）；
 *  - **权限**：运行时权限由可见 Activity（{@link PermissionActivity}）请求；
 *    拒绝/撤销都有明示状态；**不会自动切到 SpeechRecognizer**；
 *  - **音频**：默认只在内存里（{@code pendingAudio}），不写共享目录；
 *    可选的调试落盘只允许写应用私有目录，且要过 {@link AudioPathPolicy}；
 *  - **首版上限**：30 秒，从首帧起计。
 */
public class VoiceImeService extends InputMethodService {

    private static final String TAG = "CapsWriterIME";

    /** 每次送识别的音频块大小（样本数，16kHz 下约 0.5 秒）。 */
    private static final int CHUNK_SAMPLES = 8000;

    private TextView statusView;
    private Button talkButton;

    // 提交守卫（代次/密码/禁止个性化学习）。纯逻辑部分在 CommitGuard，单测覆盖。
    private final CommitGuard guard = new CommitGuard();

    // 麦克风权限状态（明示状态）。纯逻辑部分在 MicPermissionState，单测覆盖。
    private final MicPermissionState permissionState = new MicPermissionState();

    private final Handler main = new Handler(Looper.getMainLooper());
    private ExecutorService ioExecutor;

    private AudioCapture capture;
    private SocketManager socket;

    /** 本次录音对应的代次；结果回来时必须仍然匹配，否则丢弃。 */
    private int sessionGeneration = -1;
    /** 已发出、等待结果的任务：task id -> 录音时的代次。 */
    private final Map<String, Integer> pendingTasks = new HashMap<>();
    /** 正在录音。 */
    private boolean recording;
    /** 录音期间的音频（只在内存；麦克风线程写、主线程读，类内已同步）。 */
    private final AudioAccumulator pendingAudio = new AudioAccumulator();

    @Override
    public void onCreate() {
        super.onCreate();
        ioExecutor = Executors.newSingleThreadExecutor(r -> {
            Thread t = new Thread(r, "capswriter-ime-io");
            t.setDaemon(true);
            return t;
        });
    }

    @Override
    public void onDestroy() {
        stopCaptureAndCancelTask();
        closeSocket();
        if (ioExecutor != null) {
            ioExecutor.shutdownNow();
        }
        super.onDestroy();
    }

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

        // 按住说话：只有 ACTION_DOWN 才可能启动录音，ACTION_UP 结束，
        // ACTION_CANCEL（手指滑走/窗口消失）取消并丢弃本次结果。
        talkButton = new Button(this);
        talkButton.setText(R.string.ime_talk);
        int btnH = (int) (120 * getResources().getDisplayMetrics().density);
        root.addView(talkButton, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, btnH));
        talkButton.setOnTouchListener(new View.OnTouchListener() {
            @Override
            public boolean onTouch(View v, MotionEvent event) {
                switch (event.getActionMasked()) {
                    case MotionEvent.ACTION_DOWN:
                        onTalkDown();
                        return true;
                    case MotionEvent.ACTION_UP:
                        onTalkUp();
                        return true;
                    case MotionEvent.ACTION_CANCEL:
                        onTalkCancel();
                        return true;
                    default:
                        return false;
                }
            }
        });

        // 演示提交：保留 D1 的「一次提交」契约回归路径（不需要服务端）。
        Button demoButton = new Button(this);
        demoButton.setText(R.string.ime_demo);
        root.addView(demoButton, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT));
        demoButton.setOnClickListener(v -> {
            int generation = guard.currentGeneration();
            commitOnce("测试语音输入", generation);
        });

        return root;
    }

    // -- 输入会话生命周期 --------------------------------------------------

    @Override
    public void onStartInput(EditorInfo attribute, boolean restarting) {
        super.onStartInput(attribute, restarting);
        // 新会话开始：旧的录音/任务一律作废
        invalidateSession("输入会话已切换");
        guard.startInput();
        refreshPermissionState();
        updateStatus();
    }

    @Override
    public void onFinishInput() {
        invalidateSession("输入会话已结束");
        guard.finishInput();
        super.onFinishInput();
    }

    @Override
    public void onFinishInputView(boolean finishingInput) {
        // 输入视图消失（面板被收起/切走）：停录音、取消任务、丢弃迟到结果
        invalidateSession("输入法已隐藏");
        if (finishingInput) {
            // 输入会话本身也结束了
            guard.finishInput();
        }
        super.onFinishInputView(finishingInput);
    }

    @Override
    public void onWindowHidden() {
        invalidateSession("输入法已隐藏");
        super.onWindowHidden();
    }

    @Override
    public void onStartInputView(EditorInfo attribute, boolean restarting) {
        super.onStartInputView(attribute, restarting);
        refreshPermissionState();
        updateStatus();
    }

    // -- 录音交互 ----------------------------------------------------------

    private void onTalkDown() {
        if (recording) {
            return;
        }
        // 1) IME 可见
        if (!isInputViewShown()) {
            updateStatus("输入法不可见，无法录音");
            return;
        }
        // 2) 焦点有效
        EditorInfo info = getCurrentInputEditorInfo();
        if (info == null || getCurrentInputConnection() == null) {
            updateStatus("没有有效输入焦点，无法录音");
            return;
        }
        // 3) 权限
        refreshPermissionState();
        if (!permissionState.isGranted()) {
            // 明示状态，并从可见 Activity 发起请求；不自动切 SpeechRecognizer
            updateStatus(permissionState.label() + "，正在请求授权…");
            PermissionActivity.launch(this);
            return;
        }
        // 4) 服务端配置
        ServerConfig config = ServerConfigStore.load(this);
        if (!config.isComplete()) {
            updateStatus("服务端未配置：" + config.missingReason());
            return;
        }

        sessionGeneration = guard.currentGeneration();
        pendingAudio.clear();

        capture = new AudioCapture(this, new AudioCapture.Listener() {
            @Override
            public void onStarted(int actualRate) {
                // 回调在麦克风线程上，UI 更新必须切回主线程
                main.post(() -> updateStatus("录音中…"));
            }

            @Override
            public void onAudio(float[] samples) {
                // 麦克风线程：只累积，不碰 UI（AudioAccumulator 内部同步）
                pendingAudio.append(samples);
            }

            @Override
            public void onStopped() {
                main.post(() -> {
                    recording = false;
                    finishRecording();
                });
            }

            @Override
            public void onCancelled() {
                main.post(() -> {
                    recording = false;
                    clearPendingAudio();
                });
            }

            @Override
            public void onError(String code, String message) {
                main.post(() -> {
                    recording = false;
                    clearPendingAudio();
                    updateStatus("录音失败：" + message);
                });
            }
        });
        try {
            capture.start();
            recording = true;
            updateStatus("录音中…（松手结束）");
        } catch (Exception e) {
            recording = false;
            capture = null;
            updateStatus("无法启动录音：" + e.getMessage());
        }
    }

    private void onTalkUp() {
        if (!recording) {
            return;
        }
        if (capture != null) {
            capture.stop();   // 触发 onStopped -> finishRecording
        }
    }

    private void onTalkCancel() {
        // 手指滑走 / 系统取消手势：取消本次录音与任务，丢弃结果
        cancelSession();
    }

    /** 松手后：分类 → 送识别。 */
    private void finishRecording() {
        int generation = sessionGeneration;
        // 先取走音频并清空累积器，再分类
        String status = pendingAudio.classify();
        byte[] audio = pendingAudio.take();
        if (AudioQuality.STATUS_NO_INPUT.equals(status)) {
            updateStatus("没有有效音频输入");
            return;
        }
        if (AudioQuality.STATUS_NO_SPEECH.equals(status)) {
            updateStatus("未检测到语音");
            return;
        }
        if (audio.length == 0) {
            updateStatus("没有有效音频输入");
            return;
        }
        sendForRecognition(audio, generation);
    }

    /** 把音频送到服务端识别。 */
    private void sendForRecognition(byte[] audio, int generation) {
        ServerConfig config = ServerConfigStore.load(this);
        if (!config.isComplete()) {
            updateStatus("服务端未配置：" + config.missingReason());
            return;
        }
        updateStatus("识别中…");
        final SocketManager manager = ensureSocket(config);
        final String taskId = V2Protocol.newTaskId();
        pendingTasks.put(taskId, generation);
        ioExecutor.execute(() -> {
            try {
                if (!manager.isAuthenticated()) {
                    manager.connect();
                }
                manager.startTask();
                int samples = audio.length / 4;
                for (int off = 0; off < samples; off += CHUNK_SAMPLES) {
                    int len = Math.min(CHUNK_SAMPLES, samples - off);
                    byte[] part = new byte[len * 4];
                    System.arraycopy(audio, off * 4, part, 0, len * 4);
                    // seq 由 SocketManager 内部的 ChunkSequencer 递增，保证严格 1,2,3...
                    manager.sendChunk(taskId, part);
                }
                manager.endTask(taskId);
            } catch (IOException e) {
                pendingTasks.remove(taskId);
                main.post(() -> updateStatus("连接服务端失败：" + e.getMessage()));
            } catch (Exception e) {
                pendingTasks.remove(taskId);
                main.post(() -> updateStatus("识别发送失败：" + e.getMessage()));
            }
        });
    }

    // -- 会话失效 ----------------------------------------------------------

    /**
     * 会话失效：立刻停录音、取消服务端任务、丢弃迟到的识别结果。
     *
     * 代次由 {@link CommitGuard#invalidatePending()} 递增，
     * 结果回调必须用捕获的代次比对，失效后到达的结果一律不提交。
     */
    private void invalidateSession(String reason) {
        boolean wasActive = recording || !pendingTasks.isEmpty();
        cancelSession();
        if (wasActive) {
            Log.i(TAG, "会话失效：" + reason + "，已取消录音/任务");
        }
        guard.invalidatePending();
    }

    /** 取消当前录音与任务（不清空整个输入会话）。 */
    private void cancelSession() {
        if (capture != null && recording) {
            capture.cancel();
        }
        recording = false;
        capture = null;
        clearPendingAudio();
        cancelRemoteTasks();
        sessionGeneration = -1;
    }

    /** 取消服务端未完成任务。 */
    private void cancelRemoteTasks() {
        final SocketManager manager = socket;
        if (manager == null || pendingTasks.isEmpty()) {
            pendingTasks.clear();
            return;
        }
        for (Map.Entry<String, Integer> entry : pendingTasks.entrySet()) {
            final String taskId = entry.getKey();
            ioExecutor.execute(() -> {
                try {
                    manager.cancelTask(taskId);
                } catch (IOException ignored) {
                    // 任务已结束或连接已断，忽略
                }
            });
        }
        pendingTasks.clear();
    }

    private void stopCaptureAndCancelTask() {
        if (capture != null && recording) {
            capture.cancel();
        }
        recording = false;
        capture = null;
        clearPendingAudio();
        cancelRemoteTasks();
    }

    private void clearPendingAudio() {
        pendingAudio.clear();
    }

    // -- 连接 --------------------------------------------------------------

    private SocketManager ensureSocket(ServerConfig config) {
        if (socket != null) {
            return socket;
        }
        socket = new SocketManager(
                new SocketManager.Config(config.host, config.port, config.token,
                        config.certSha256, config.language, config.context),
                new SocketManager.Listener() {
                    @Override
                    public void onAuthenticated(String certSha256) {
                        main.post(() -> updateStatus("已连接服务器"));
                    }

                    @Override
                    public void onStartAck(String taskId) {
                        main.post(() -> updateStatus("识别中…"));
                    }

                    @Override
                    public void onPartial(V2Protocol.Partial partial) {
                        // 进度帧只有进度，没有文本
                    }

                    @Override
                    public void onFinal(V2Protocol.FinalResult result) {
                        main.post(() -> onRecognitionResult(result));
                    }

                    @Override
                    public void onError(String code, String message) {
                        main.post(() -> updateStatus("服务端错误：" + message));
                    }

                    @Override
                    public void onClosed() {
                        main.post(() -> updateStatus("与服务器连接已断开"));
                    }
                });
        return socket;
    }

    private void closeSocket() {
        SocketManager manager = socket;
        socket = null;
        if (manager != null) {
            manager.close();
        }
    }

    /** 识别结果回来：代次不匹配说明会话已失效，直接丢弃。 */
    private void onRecognitionResult(V2Protocol.FinalResult result) {
        Integer generation = pendingTasks.remove(result.id);
        if (generation == null) {
            Log.i(TAG, "丢弃未知任务的识别结果");
            return;
        }
        if (generation != guard.currentGeneration()) {
            Log.i(TAG, "丢弃失效会话的识别结果");
            updateStatus("结果已失效，已丢弃");
            return;
        }
        if (!result.isOk()) {
            updateStatus("未识别出文本（" + (result.status.isEmpty() ? "空" : result.status) + "）");
            return;
        }
        commitOnce(result.text, generation);
    }

    // -- 提交 --------------------------------------------------------------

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
        Log.i(TAG, "commit generation=" + generation
                + " ok=" + ok + " text=" + text);
        if (statusView != null) {
            statusView.setText(ok ? ("已提交：" + text) : ("提交失败，仅预览：" + text));
        }
        return ok;
    }

    // -- 状态 --------------------------------------------------------------

    /** 与系统对账权限状态；被撤销时立刻停录音、取消任务、丢弃结果。 */
    private void refreshPermissionState() {
        boolean grantedNow = PermissionStore.isGranted(this);
        boolean wasGranted = permissionState.isGranted();
        permissionState.onSystemCheck(grantedNow);
        if (wasGranted && !grantedNow) {
            // 权限被撤销：立即停录音、取消任务、丢弃结果
            invalidateSession("麦克风权限已被撤销");
            updateStatus(permissionState.label());
        }
    }

    private void updateStatus(String text) {
        if (statusView != null) {
            statusView.setText(text);
        }
    }

    private void updateStatus() {
        if (!permissionState.isGranted()) {
            updateStatus(permissionState.label());
        } else if (recording) {
            updateStatus("录音中…（松手结束）");
        } else {
            updateStatus(getString(R.string.ime_hint));
        }
    }

    /**
     * 可选的调试落盘：只允许写应用私有目录。
     *
     * 默认不启用（音频只在内存里）；启用时也必须过
     * {@link AudioPathPolicy}，共享目录一律拒绝。
     */
    static boolean writeDebugAudio(File filesDir, File target, byte[] data) {
        if (!AudioPathPolicy.isAppPrivatePath(filesDir, target)) {
            return false;
        }
        try (FileOutputStream out = new FileOutputStream(target)) {
            out.write(data);
            return true;
        } catch (IOException e) {
            return false;
        }
    }
}
