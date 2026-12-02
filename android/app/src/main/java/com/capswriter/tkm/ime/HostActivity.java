package com.capswriter.tkm.ime;

import android.Manifest;
import android.app.Activity;
import android.content.pm.PackageManager;
import android.os.Bundle;
import android.text.InputType;
import android.view.ViewGroup;
import android.widget.EditText;
import android.widget.LinearLayout;

/**
 * D1 验证用宿主界面：一个可编辑框，用于触发 IME 并读回 commitText 结果。
 * 仅供 instrumentation/adb 验证使用，不参与生产输入流程。
 *
 * E 批额外负责请求 RECORD_AUDIO 运行时权限（IME Service 自身无法弹权限框）。
 */
public class HostActivity extends Activity {
    public static final String EXTRA_PASSWORD = "password";
    public EditText edit;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        edit = new EditText(this);
        edit.setId(0x7f00abcd);
        edit.setHint("在此输入");
        edit.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_MULTI_LINE);
        if (getIntent() != null && getIntent().getBooleanExtra(EXTRA_PASSWORD, false)) {
            edit.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        }
        root.addView(edit, new ViewGroup.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        setContentView(root);
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, 1001);
        }
    }
}
