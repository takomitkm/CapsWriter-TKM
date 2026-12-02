# CapsWriter TKM — Android 输入法（D1 录音 + D2 LAN v2 客户端）

原生 Android `InputMethodService`，语音输入实现。识别后端走 **LAN v2**（PC 端
`core/server/connection/v2_asr.py`），端侧 sherpa-onnx 仍在计划中。

## 当前能力

### D1 录音

- **按住说话**：`VoiceImeService` 输入面板上的「按住说话」按钮。
  只有「IME 可见 + 焦点有效 + 用户明确按住」三者同时成立才会启动 `AudioRecord`；
  松手结束并送识别，`ACTION_CANCEL`（手指滑走/窗口消失）取消并丢弃本次结果。
- **采集格式**：PCM16LE / 单声道，优先 16kHz；设备不支持时用设备实际采样率采集，
  再经**有状态低通 + 插值**重采样到 16kHz（`PcmResampler`）。
  归一化按 `sample / 32768f`，转成 Float32LE（`PcmConverter`）。
- **首版 30 秒上限**，**从首帧起计**（`RecordingBudget`），到期自动收尾送识别。
- **短/静音分类**（`AudioQuality`）：与 PC 端 `schema.Result.status` 同名——
  `no_input`（太短/无音频）、`no_speech`（数字静音）、`ok`。
  静音判定用「最大帧 RMS」而非整段 RMS，避免长录音里的短语音被静音稀释。
- **权限**：运行时权限由**可见 Activity**（`permission/PermissionActivity`）请求——
  IME 服务没有弹系统对话框的能力。拒绝 / 永久拒绝 / 被撤销都有明示状态
  （`MicPermissionState`）。**不会自动切到 SpeechRecognizer**，只提示用户去授权。
- **会话失效**：`onStartInput` / `onFinishInput` / 窗口隐藏 / 权限被撤销 / 触摸取消，
  都会立刻停录音、取消服务端任务、丢弃迟到的识别文本。
  复用 `CommitGuard` 的代次机制（新增 `invalidatePending()`：
  代次递增让在途结果作废，但**不结束编辑器会话**，面板重新拉起后仍可继续用）。
- **音频默认只在内存**（`AudioAccumulator`），不写共享目录；
  可选的调试落盘也必须过 `AudioPathPolicy`（只允许应用私有目录）。

### D2 LAN v2 客户端

`net/SocketManager.java` + `net/V2Protocol.java`，与 PC 端 v2 端点严格对齐：

| 帧 | 内容 |
|---|---|
| 握手 | `Sec-WebSocket-Protocol: capswriter-asr.v2` + `auth` 帧（token） |
| `auth` | `{type, protocol, token}` → `auth_ok{type, protocol, cert_sha256}` |
| `start` | `{type, id(uuid), source:'mic', pcm:'f32le', sample_rate:16000, channels:1, language, context}` |
| `chunk` | `{type, id, seq(从1严格递增), data(base64 f32le)}` |
| `end` | `{type, id, seq(下一个序号)}` |
| `cancel` | `{type, id}` |
| `final` | `{type, id, status, code, text, error, duration_ms}` |

- **TLS 走证书指纹固定**（`net/CertPin`）：不依赖系统 CA、不校验主机名；
  `auth_ok` 回报的 `cert_sha256` 与配对时记录的不一致时判定「证书已变化，必须重新配对」。
- WebSocket 用自带的最小实现（`net/WebSocketCodec` + `net/WsHandshake`），不引第三方依赖。
- 服务端地址/端口/token/指纹存 SharedPreferences（`asr/ServerConfigStore`），
  在 `HostActivity` 里配置。

### 提交契约（沿用 D1）

- 一次提交：主线程调用一次 `InputConnection.commitText(text, 1)`，检查返回值；
  失败只预览、不自动重试，避免重复上屏。
- 守卫：编辑器代次、密码框（`TYPE_TEXT_VARIATION_PASSWORD/VISIBLE_PASSWORD/WEB_PASSWORD`）、
  `IME_FLAG_NO_PERSONALIZED_LEARNING` 均拒绝提交。

## 构建

工具链（本机 `S:\apps\android-toolchain`，不写入系统 PATH）：

- JDK 17（Temurin）
- Android SDK：build-tools 34.0.0、platforms;android-34、platform-tools
- Gradle 8.9

```bash
cd android
export JAVA_HOME="S:/apps/android-toolchain/jdk/jdk-17.0.21.1+2"
export ANDROID_HOME="S:/apps/android-toolchain/sdk"
sh gradlew :app:assembleDebug
sh gradlew :app:testDebugUnitTest
```

产物：`android/app/build/outputs/apk/debug/app-debug.apk`

依赖走阿里云 Maven 镜像（`settings.gradle.kts`），因为本机/校机直连 `dl.google.com` 不通。
单测额外依赖 `org.json:json`（仅 `testImplementation`）：android.jar 里的 `org.json` 是
未实现的桩，JVM 单测调用会抛 `Stub!`；主源码集仍用平台自带的 `org.json`。

## 单元测试（106 个，纯 JVM，不依赖真机）

| 测试 | 覆盖 |
|---|---|
| `PcmResamplerTest` | 有状态（分块 == 整块）、比例、抗混叠（12kHz 残余 < 2%）、通带幅度、直通 |
| `PcmConverterTest` | 归一化比例、Float32LE 小端字节序、往返 |
| `AudioAccumulatorTest` | 统计口径、分类、并发安全 |
| `AudioQualityTest` | no_input / no_speech / ok 判定 |
| `AudioPathPolicyTest` | 只允许应用私有目录，共享目录拒绝、`..` 逃逸拒绝 |
| `RecordingBudgetTest` | 30 秒上限、从首帧起计 |
| `MicPermissionStateTest` | 拒绝 / 永久拒绝 / 撤销的明示状态 |
| `V2ProtocolTest` | 与服务端一致的帧字段与取值 |
| `ChunkSequencerTest` | seq 从 1 递增、end 带下一个序号 |
| `WebSocketCodecTest` | 帧编解码、掩码、握手（含 RFC 6455 示例） |
| `ServerConfigTest` | 配置完整性与缺项明示 |
| `CommitGuardTest` | 代次守卫 + `invalidatePending` 语义 |

## 真机验证（110 ZTE A2020U Pro，Android 10 / API 29 / arm64-v8a）

```bash
adb connect 192.168.1.110:16132
adb install -r app-debug.apk
adb shell ime enable com.capswriter.tkm.ime/.VoiceImeService
adb shell ime set com.capswriter.tkm.ime/.VoiceImeService
adb shell am start -n com.capswriter.tkm.ime/.HostActivity
# 在 HostActivity 里填服务端地址/端口/token/证书指纹 -> 保存
# 点击输入框聚焦 -> 按住 IME 面板「按住说话」-> 松手
adb shell uiautomator dump /sdcard/u.xml   # 读回 EditText 文本
```

PC 端需要开启 v2 并配对（`config_server.py` 的 `v2_*` 段），证书指纹填 PC 端的
`v2_pairing_cert_fp`。

## 已验证（无真机）

- `sh gradlew :app:assembleDebug` 与 `:app:testDebugUnitTest` 全绿（106 tests）。
- **协议对齐已用真实 PC 端 v2 端点验证**（临时脚本，已回收）：
  用 `core/server/connection/v2_asr.py` 起 WSS 服务端，Android 侧 `SocketManager` 连上去，
  走完 auth → start → chunk → end → final 全流程；
  服务端收到的任务 `samples=64000 dur=4.000s redact=True lang=auto` 与客户端发送一致。
  负路径同样验证：错误 token → 服务端回 `auth_failed`；证书指纹不匹配 → TLS 握手直接拒绝。

## 待验证（必须真机）

- `AudioRecord` 实际行为：设备是否支持 16kHz、重采样路径是否被走到、
  `VOICE_RECOGNITION` 源是否可用。
- 运行时权限弹窗（`PermissionActivity`）的实际交互与「拒绝/不再询问」的分支。
- 真机 WSS 连通（Wi-Fi 隔离、自签证书在 Android 上的信任链）。
- 30 秒上限的实时行为、录音期间切走/隐藏面板的竞态。

## 未做（按计划后续批次）

- 设置界面（当前用 `HostActivity` 代填）、端侧 sherpa-onnx + SenseVoice。
- 热词、文件转录。
