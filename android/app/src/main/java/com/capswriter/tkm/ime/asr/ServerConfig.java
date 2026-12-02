package com.capswriter.tkm.ime.asr;

import com.capswriter.tkm.ime.net.CertPin;

/**
 * LAN v2 服务端连接参数（纯数据，不依赖 Android 框架）。
 *
 * 字段与 PC 端 {@code config_server.py} 的 v2 段一一对应：
 *  - host / port：服务端监听地址（v2 默认 127.0.0.1:6017，跨机需显式改成 0.0.0.0）；
 *  - token：配对凭据（移动端持有，不写日志）；
 *  - certSha256：配对时记录的证书指纹，用于 TLS 固定。
 */
public final class ServerConfig {

    public final String host;
    public final int port;
    public final String token;
    public final String certSha256;
    public final String language;
    public final String context;

    public ServerConfig(String host, int port, String token, String certSha256,
                        String language, String context) {
        this.host = host == null ? "" : host.trim();
        this.port = port;
        this.token = token == null ? "" : token;
        this.certSha256 = CertPin.normalize(certSha256);
        this.language = language == null || language.trim().isEmpty() ? "auto" : language.trim();
        this.context = context == null ? "" : context;
    }

    /** 是否具备连接所需的最小信息。 */
    public boolean isComplete() {
        return !host.isEmpty() && port > 0 && port <= 65535
                && !token.isEmpty() && certSha256.length() == 64;
    }

    /** 缺什么（用于给用户明示状态）。 */
    public String missingReason() {
        if (host.isEmpty()) {
            return "未配置服务端地址";
        }
        if (port <= 0 || port > 65535) {
            return "服务端端口非法";
        }
        if (token.isEmpty()) {
            return "未配置配对凭据";
        }
        if (certSha256.length() != 64) {
            return "未配置有效的证书指纹";
        }
        return "";
    }

    @Override
    public String toString() {
        // 不回显 token
        return "ServerConfig{host=" + host + ", port=" + port
                + ", certSha256=" + (certSha256.isEmpty() ? "-" : certSha256.substring(0, 8) + "…")
                + ", language=" + language + '}';
    }
}
