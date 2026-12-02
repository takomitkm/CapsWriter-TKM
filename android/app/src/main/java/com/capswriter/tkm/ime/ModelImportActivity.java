package com.capswriter.tkm.ime;

import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.database.Cursor;
import android.net.Uri;
import android.os.Bundle;
import android.provider.OpenableColumns;
import android.view.ViewGroup;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import com.capswriter.tkm.ime.asr.ModelInstaller;

import java.io.FileNotFoundException;
import java.io.IOException;
import java.io.InputStream;
import java.util.HashMap;
import java.util.HashSet;
import java.util.Map;
import java.util.Set;

/**
 * 模型导入页：用 SAF ({@link Intent#ACTION_OPEN_DOCUMENT}) 选择模型文件，
 * 在后台完成签名清单校验 + SHA256 校验 + staging + 原子切换。
 *
 * 需选择的文件：model.int8.onnx、tokens.txt、model-manifest.json、model-manifest.sig
 * （支持一次多选）。
 */
public class ModelImportActivity extends Activity {

    private static final int REQUEST_PICK = 1001;

    private TextView statusView;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        int pad = (int) (16 * getResources().getDisplayMetrics().density);
        root.setPadding(pad, pad, pad, pad);
        statusView = new TextView(this);
        statusView.setTextSize(16);
        statusView.setText("请选择模型文件（model.int8.onnx / tokens.txt / model-manifest.json / model-manifest.sig）");
        root.addView(statusView, new LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));
        setContentView(root);
        if (savedInstanceState == null) {
            launchPicker();
        }
    }

    private void launchPicker() {
        Intent intent = new Intent(Intent.ACTION_OPEN_DOCUMENT);
        intent.addCategory(Intent.CATEGORY_OPENABLE);
        intent.setType("*/*");
        intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
        try {
            startActivityForResult(intent, REQUEST_PICK);
        } catch (ActivityNotFoundException e) {
            toast("系统没有文件选择器");
            finish();
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode != REQUEST_PICK) {
            return;
        }
        if (resultCode != RESULT_OK || data == null) {
            finish();
            return;
        }
        Set<Uri> uris = new HashSet<>();
        if (data.getClipData() != null) {
            for (int i = 0; i < data.getClipData().getItemCount(); i++) {
                Uri uri = data.getClipData().getItemAt(i).getUri();
                if (uri != null) {
                    uris.add(uri);
                }
            }
        } else if (data.getData() != null) {
            uris.add(data.getData());
        }
        if (uris.isEmpty()) {
            finish();
            return;
        }
        SafSource source;
        try {
            source = new SafSource(uris);
        } catch (IllegalArgumentException e) {
            statusView.setText("导入失败: " + e.getMessage());
            return;
        }
        statusView.setText("正在校验签名与 SHA256，请勿退出…");
        final SafSource finalSource = source;
        new Thread(() -> {
            ModelInstaller installer = OfflineRuntime.installer(this);
            boolean ok = installer.install(finalSource);
            runOnUiThread(() -> {
                if (ok) {
                    toast("模型安装成功");
                    setResult(RESULT_OK);
                } else {
                    statusView.setText("导入失败: " + installer.getDetail());
                }
                finish();
            });
        }, "model-import").start();
    }

    private void toast(String text) {
        Toast.makeText(this, text, Toast.LENGTH_LONG).show();
    }

    /** SAF 多选结果到安装器文件来源的适配。 */
    private final class SafSource implements ModelInstaller.Source {
        private final Map<String, Uri> byName = new HashMap<>();

        SafSource(Set<Uri> uris) {
            for (Uri uri : uris) {
                String name = displayName(uri);
                if (name == null || name.isEmpty()) {
                    throw new IllegalArgumentException("无法读取文件名: " + uri);
                }
                if (byName.put(name, uri) != null) {
                    throw new IllegalArgumentException("文件名重复: " + name);
                }
            }
        }

        private String displayName(Uri uri) {
            try (Cursor cursor = getContentResolver().query(uri,
                    new String[]{OpenableColumns.DISPLAY_NAME}, null, null, null)) {
                if (cursor != null && cursor.moveToFirst()) {
                    int index = cursor.getColumnIndex(OpenableColumns.DISPLAY_NAME);
                    if (index >= 0) {
                        return cursor.getString(index);
                    }
                }
            } catch (RuntimeException ignored) {
                // 某些 provider 不支持 query，退回路径最后一段
            }
            String path = uri.getLastPathSegment();
            return path != null ? path : "";
        }

        @Override
        public Set<String> list() {
            return new HashSet<>(byName.keySet());
        }

        @Override
        public InputStream open(String name) throws IOException {
            Uri uri = byName.get(name);
            if (uri == null) {
                throw new FileNotFoundException(name);
            }
            InputStream in = getContentResolver().openInputStream(uri);
            if (in == null) {
                throw new FileNotFoundException(name);
            }
            return in;
        }
    }
}
