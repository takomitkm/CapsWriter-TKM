package com.capswriter.tkm.ime.permission;

import android.Manifest;
import android.app.Activity;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.os.Bundle;
import android.widget.TextView;

/**
 * 可见 Activity，用来请求 RECORD_AUDIO 运行时权限。
 *
 * 为什么必须有 Activity：Android 的运行时权限弹窗只能由 Activity 发起，
 * IME 服务（Service）没有弹窗能力，也不该自己弹。所以 IME 里点「授权」时
 * 启动这个 Activity，由它弹系统对话框，再把结果写回
 * {@link PermissionStore}（IME 随时可查）。
 *
 * 明确不做的事：**不自动切到 SpeechRecognizer**。权限不可用时只提示用户，
 * 让用户自己决定去系统设置里开。
 */
public class PermissionActivity extends Activity {

    /** 请求码。 */
    public static final int REQUEST_CODE = 0x5EC0;

    private TextView statusView;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        statusView = new TextView(this);
        int pad = (int) (24 * getResources().getDisplayMetrics().density);
        statusView.setPadding(pad, pad, pad, pad);
        setContentView(statusView);

        if (PermissionStore.isGranted(this)) {
            PermissionStore.recordOutcome(this, true, false);
            finish();
            return;
        }
        statusView.setText("正在请求麦克风权限…");
        requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, REQUEST_CODE);
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] results) {
        super.onRequestPermissionsResult(requestCode, permissions, results);
        if (requestCode != REQUEST_CODE) {
            return;
        }
        boolean granted = results.length > 0
                && results[0] == PackageManager.PERMISSION_GRANTED;
        // shouldShowRequestPermissionRationale 为 false 且被拒 = 用户勾了「不再询问」
        boolean canAskAgain = !granted && shouldShowRequestPermissionRationale(
                Manifest.permission.RECORD_AUDIO);
        PermissionStore.recordOutcome(this, granted, canAskAgain);
        finish();
    }

    /** 启动权限请求（由 IME 调用）。 */
    public static void launch(Context context) {
        Intent intent = new Intent(context, PermissionActivity.class);
        // 从 Service（IME）启动 Activity 必须带 NEW_TASK
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        context.startActivity(intent);
    }
}
