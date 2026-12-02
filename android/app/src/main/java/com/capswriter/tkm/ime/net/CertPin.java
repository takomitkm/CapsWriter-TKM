package com.capswriter.tkm.ime.net;

import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.security.cert.CertificateEncodingException;
import java.security.cert.CertificateException;
import java.security.cert.X509Certificate;

import javax.net.ssl.HostnameVerifier;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLSession;
import javax.net.ssl.SSLSocketFactory;
import javax.net.ssl.TrustManager;
import javax.net.ssl.X509TrustManager;

/**
 * 证书指纹固定的纯逻辑部分（只依赖 JDK 的 TLS API，JVM 与 Android 通用）。
 *
 * 与 PC 端 {@code core/server/connection/v2_asr.py} 对齐：
 *  - PC 端的指纹是「PEM 证书转 DER 后的 SHA-256 小写 hex」；
 *  - Java 端 {@link X509Certificate#getEncoded()} 给的就是 DER，两者可比。
 *
 * 因此配对时只需把 PC 端的 cert 指纹填进来，客户端就按指纹认证书，
 * 不依赖系统 CA（LAN 场景是自签证书），也不再依赖主机名
 * （指纹本身就是身份，替代 CN/SAN 校验）。
 */
public final class CertPin {

    private CertPin() {
    }

    /**
     * 归一化指纹：去掉 {@code sha256:} 前缀、冒号、空格，转小写。
     * 与 PC 端 {@code normalize_fingerprint} 同规则。
     */
    public static String normalize(String value) {
        if (value == null) {
            return "";
        }
        String text = value.trim().toLowerCase();
        if (text.startsWith("sha256:")) {
            text = text.substring("sha256:".length());
        }
        return text.replace(":", "").replace(" ", "");
    }

    /** 计算证书 DER 的 SHA-256 指纹（小写 hex）。 */
    public static String fingerprintOf(X509Certificate cert) {
        if (cert == null) {
            return "";
        }
        try {
            MessageDigest md = MessageDigest.getInstance("SHA-256");
            byte[] digest = md.digest(cert.getEncoded());
            StringBuilder sb = new StringBuilder(digest.length * 2);
            for (byte b : digest) {
                sb.append(Character.forDigit((b >> 4) & 0x0F, 16));
                sb.append(Character.forDigit(b & 0x0F, 16));
            }
            return sb.toString();
        } catch (NoSuchAlgorithmException e) {
            throw new IllegalStateException("SHA-256 不可用", e);
        } catch (CertificateEncodingException e) {
            // 证书编码失败 -> 指纹不可得，按不匹配处理
            return "";
        }
    }

    /** 指纹是否匹配（两侧都先归一化）。 */
    public static boolean matches(String expected, String actual) {
        String a = normalize(expected);
        String b = normalize(actual);
        return !a.isEmpty() && a.equals(b);
    }

    /**
     * 只信任指纹匹配的证书的 TrustManager。
     *
     * @param expectedFingerprint 配对时记录的证书指纹（任意常见写法）
     */
    public static X509TrustManager trustManager(String expectedFingerprint) {
        final String expected = normalize(expectedFingerprint);
        return new X509TrustManager() {
            @Override
            public void checkClientTrusted(X509Certificate[] chain, String authType) {
                // 客户端证书本版本不用
            }

            @Override
            public void checkServerTrusted(X509Certificate[] chain, String authType)
                    throws CertificateException {
                if (chain == null || chain.length == 0) {
                    throw new CertificateException("证书链为空");
                }
                String actual = fingerprintOf(chain[0]);
                if (!matches(expected, actual)) {
                    throw new CertificateException("证书指纹不匹配，期望 " + expected + " 实际 " + actual);
                }
            }

            @Override
            public X509Certificate[] getAcceptedIssuers() {
                return new X509Certificate[0];
            }
        };
    }

    /** 基于指纹固定的 SSLContext。 */
    public static SSLContext sslContext(String expectedFingerprint) throws Exception {
        SSLContext ctx = SSLContext.getInstance("TLS");
        ctx.init(null, new TrustManager[]{trustManager(expectedFingerprint)}, null);
        return ctx;
    }

    /** 基于指纹固定的 SSLSocketFactory。 */
    public static SSLSocketFactory socketFactory(String expectedFingerprint) throws Exception {
        return sslContext(expectedFingerprint).getSocketFactory();
    }

    /**
     * 主机名校验器：指纹固定模式下恒为 true。
     *
     * 身份由证书指纹保证（LAN 自签证书通常没有匹配内网 IP 的 SAN），
     * 这里不能退回系统 CA 校验，否则自签证书一律连不上。
     */
    public static HostnameVerifier hostnameVerifier() {
        return new HostnameVerifier() {
            @Override
            public boolean verify(String hostname, SSLSession session) {
                return true;
            }
        };
    }
}
