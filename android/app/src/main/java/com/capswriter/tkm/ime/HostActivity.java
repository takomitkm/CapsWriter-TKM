package com.capswriter.tkm.ime;

import android.Manifest;
import android.app.Activity;
import android.content.pm.PackageManager;
import android.os.Bundle;
import android.text.InputType;
import android.view.ViewGroup;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import com.capswriter.tkm.ime.asr.ServerConfig;
import com.capswriter.tkm.ime.asr.ServerConfigStore;
import com.capswriter.tkm.ime.permission.PermissionActivity;
import com.capswriter.tkm.ime.permission.PermissionStore;

/**
 * D1 验证用宿主界面。
 *
 * 用途：
 *  - 一个可编辑框，用于触发 IME 并读回 commitText 结果；
 *  - 服务器连接参数（地址/端口/配对凭据/证书指纹）配置，供真机联调使用；
 *  - 麦克风权限状态显示（权限请求由可见 Activity 发起）。
 *
 * 仅供 instrumentation/adb 验证使用，不参与生产输入流程。
 *
 * E 批额外负责请求 RECORD_AUDIO 运行时权限（IME Service 自身无法弹权限框）。
 */
public class HostActivity extends Activity {
    public static final String EXTRA_PASSWORD = "password";
    public EditText edit;

    private EditText hostEdit;
    private EditText portEdit;
    private EditText tokenEdit;
    private EditText certFpEdit;
    private TextView permissionStatus;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        int pad = (int) (12 * getResources().getDisplayMetrics().density);
        root.setPadding(pad, pad, pad, pad);

        edit = new EditText(this);
        // 用真实资源 ID：D1 时期硬编码的 0x7f00abcd 不在资源表里，
        // 每次布局刷新都会打 "Invalid ID 0x7f00abcd"。
        edit.setId(R.id.host_input);
        edit.setHint("在此输入");
        edit.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_MULTI_LINE);
        if (getIntent() != null && getIntent().getBooleanExtra(EXTRA_PASSWORD, false)) {
            edit.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        }
        root.addView(edit, new ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        root.addView(label("服务端地址"), lpWrap());
        hostEdit = field(root, "192.168.1.10");
        root.addView(label("服务端端口"), lpWrap());
        portEdit = field(root, "6017");
        root.addView(label("配对凭据 token"), lpWrap());
        tokenEdit = field(root, "");
        root.addView(label("证书指纹 sha256"), lpWrap());
        certFpEdit = field(root, "");

        ServerConfig current = ServerConfigStore.load(this);
        hostEdit.setText(current.host);
        portEdit.setText(String.valueOf(current.port));
        tokenEdit.setText(current.token);
        certFpEdit.setText(current.certSha256);

        Button saveButton = new Button(this);
        saveButton.setText("保存配置");
        root.addView(saveButton, lpWrap());
        saveButton.setOnClickListener(v -> saveConfig());

        Button permButton = new Button(this);
        permButton.setText("请求麦克风权限");
        root.addView(permButton, lpWrap());
        permButton.setOnClickListener(v -> PermissionActivity.launch(this));

        permissionStatus = new TextView(this);
        root.addView(permissionStatus, lpWrap());

        Button refreshButton = new Button(this);
        refreshButton.setText("刷新权限状态");
        root.addView(refreshButton, lpWrap());
        refreshButton.setOnClickListener(v -> refreshPermissionStatus());

        refreshPermissionStatus();
        setContentView(root);
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, 1001);
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        refreshPermissionStatus();
    }

    private void refreshPermissionStatus() {
        if (permissionStatus == null) {
            return;
        }
        boolean granted = PermissionStore.isGranted(this);
        permissionStatus.setText("麦克风权限：" + (granted ? "已授予" : "未授予")
                + "（上次结果：" + (PermissionStore.lastOutcome(this).isEmpty()
                ? "无" : PermissionStore.lastOutcome(this)) + "）");
    }

    private void saveConfig() {
        int port;
        try {
            port = Integer.parseInt(portEdit.getText().toString().trim());
        } catch (NumberFormatException e) {
            Toast.makeText(this, "端口不是数字", Toast.LENGTH_SHORT).show();
            return;
        }
        ServerConfig config = new ServerConfig(
                hostEdit.getText().toString(),
                port,
                tokenEdit.getText().toString(),
                certFpEdit.getText().toString(),
                "auto",
                "");
        ServerConfigStore.set(this, config);
        Toast.makeText(this, config.isComplete() ? "配置已保存" : ("已保存，但缺少：" + config.missingReason()),
                Toast.LENGTH_LONG).show();
    }

    private TextView label(String text) {
        TextView tv = new TextView(this);
        tv.setText(text);
        return tv;
    }

    private EditText field(LinearLayout root, String hint) {
        EditText et = new EditText(this);
        et.setHint(hint);
        et.setInputType(InputType.TYPE_CLASS_TEXT);
        root.addView(et, lpWrap());
        return et;
    }

    private LinearLayout.LayoutParams lpWrap() {
        return new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
    }
}
