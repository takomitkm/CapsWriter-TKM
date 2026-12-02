package com.capswriter.tkm.ime.asr;

import android.content.Context;
import android.content.SharedPreferences;

/**
 * LAN 服务端配置的持久化（SharedPreferences）。
 *
 * D1 还没有设置界面，参数由 {@link #set} 写入（宿主 Activity / adb 均可）。
 * token 存在应用私有偏好里，不写日志。
 */
public final class ServerConfigStore {

    private static final String PREFS = "capswriter_server";

    private static final String KEY_HOST = "host";
    private static final String KEY_PORT = "port";
    private static final String KEY_TOKEN = "token";
    private static final String KEY_CERT_FP = "cert_sha256";
    private static final String KEY_LANGUAGE = "language";
    private static final String KEY_CONTEXT = "context";

    private ServerConfigStore() {
    }

    private static SharedPreferences prefs(Context context) {
        return context.getApplicationContext().getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    /** 读取当前配置。 */
    public static ServerConfig load(Context context) {
        SharedPreferences p = prefs(context);
        return new ServerConfig(
                p.getString(KEY_HOST, ""),
                p.getInt(KEY_PORT, 6017),
                p.getString(KEY_TOKEN, ""),
                p.getString(KEY_CERT_FP, ""),
                p.getString(KEY_LANGUAGE, "auto"),
                p.getString(KEY_CONTEXT, ""));
    }

    /** 写入配置。 */
    public static void set(Context context, ServerConfig config) {
        prefs(context).edit()
                .putString(KEY_HOST, config.host)
                .putInt(KEY_PORT, config.port)
                .putString(KEY_TOKEN, config.token)
                .putString(KEY_CERT_FP, config.certSha256)
                .putString(KEY_LANGUAGE, config.language)
                .putString(KEY_CONTEXT, config.context)
                .apply();
    }
}
