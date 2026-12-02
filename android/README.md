# CapsWriter TKM — Android 输入法（双后端：局域网 v2 / 端侧离线）

原生 Android `InputMethodService`。**录音栈只有一套**（`AudioCapture` + `AudioAccumulator`：
采样率回退、重采样、质量分类、30 秒上限），**识别后端有两个**，在 IME 面板上一键切换：

- **局域网 v2**：`SocketManager` 走 `capswriter-asr.v2`（PC 端 `core/server/connection/v2_asr.py`），
  音频以 f32le 分块上传，PC 上跑大模型；
- **端侧离线**：`OfflineAsrEngine`（sherpa-onnx + SenseVoiceSmall int8），模型与 APK 分离、
  导入前验签验哈希，离线可用、无需 INTERNET 权限。

两个后端共用同一个提交契约（`CommitGuard`：代次 / 密码框 / 禁止个性化学习），
都遵守「一次提交、失败不重试、会话失效即丢弃迟到结果」。

## 当前能力

### D1 提交契约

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

### E 批端侧离线识别

- 框架：`sherpa-onnx` 官方 AAR **v1.13.8**（固定 SHA256，构建时下载到 `app/libs/`，不入库）。
- 模型：`sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17`（`model.int8.onnx` 约 228 MiB
  + `tokens.txt`），**绝不进 APK**。
- 导入：IME 面板「导入模型」→ SAF `ACTION_OPEN_DOCUMENT` 多选四个文件 →
  签名 manifest 校验（内置 RSA 公钥）→ 逐文件 SHA256/size 校验 → `noBackupFilesDir` staging →
  原子切换；失败保留上次可用版本，启动时校验失败自动回滚。
- 识别：`OfflineAsrEngine` 单后台线程串行加载/推理；`cancelPending()` 后迟到结果直接丢弃。
- 提交：识别结果回到主线程，复用 D1 的 `CommitGuard`（代次/密码框/禁止个性化学习）。
- flavor：
  - `offline`：**无 INTERNET 权限**（`src/offline/AndroidManifest.xml` 显式 `tools:node="remove"`）。
  - `lan`：声明 INTERNET，为 D2 LAN v2 预留。

## 构建

工具链（本机 `S:\apps\android-toolchain`，不写入系统 PATH）：

- JDK 17（Temurin）
- Android SDK：build-tools 34.0.0、platforms;android-34、platform-tools
- Gradle 8.9（仓库自带 wrapper）

```bash
cd android
export JAVA_HOME="S:/apps/android-toolchain/jdk/jdk-17.0.21.1+2"
export ANDROID_HOME="S:/apps/android-toolchain/sdk"
sh gradlew :app:assembleDebug :app:testDebugUnitTest
```

产物：

- `android/app/build/outputs/apk/offline/debug/app-offline-debug.apk`（端侧离线，无 INTERNET）
- `android/app/build/outputs/apk/lan/debug/app-lan-debug.apk`（D2 预留）

sherpa-onnx AAR 由 Gradle 任务 `fetchSherpaAar` 按固定 SHA256 校验后下载。离线环境可预先把
AAR 放到任意路径，并用 `-PsherpaAar=/path/to/sherpa-onnx-1.13.8.aar` 构建。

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

## 模型准备（模型与 APK 分离）

官方来源与校验值（本机已下载到 `S:/apps/android-toolchain/models/sensevoice-int8/`）：

| 文件 | 大小 | SHA256 |
|---|---:|---|
| `model.int8.onnx` | 239,233,841 | `c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51` |
| `tokens.txt` | 315,894 | `f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc` |

模型压缩包：
`sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17.tar.bz2`
（163,002,883 bytes，sha256 `7d1efa2138a65b0b488df37f8b89e3d91a60676e416f515b952358d83dfd347e`，
https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/ ）

AAR：
https://github.com/k2-fsa/sherpa-onnx/releases/download/v1.13.8/sherpa-onnx-1.13.8.aar
（50,129,134 bytes，sha256 `633c24321e06b1fe79feafa03ea16cbc0f8a286641e2da3559bac91bdb13bd96`）

### 生成/签名/校验清单

```bash
python android/tools/model_manifest.py create --model-dir /path/to/sensevoice-int8
python android/tools/model_manifest.py sign \
    --manifest /path/to/sensevoice-int8/model-manifest.json \
    --private-key /path/to/sensevoice-manifest-key.pem
python android/tools/model_manifest.py verify \
    --model-dir /path/to/sensevoice-int8 \
    --manifest /path/to/sensevoice-int8/model-manifest.json \
    --signature /path/to/sensevoice-int8/model-manifest.sig \
    --public-key /path/to/sensevoice-manifest-key.pub.der
```

APK 内置公钥在 `ModelManifestVerifier.PINNED_PUBLIC_KEY_BASE64`。生产签名私钥**不入库**，
当前保存在 `S:/apps/android-toolchain/keys/sensevoice-manifest-key.pem`（丢失后需重新生成
密钥对并更新 APK 内置公钥）。

### 导入到手机

1. 把 `model.int8.onnx`、`tokens.txt`、`model-manifest.json`、`model-manifest.sig` 拷到手机
   （任意 SAF 可访问目录）。
2. 启用 IME 后在输入面板点「导入模型」，多选上述四个文件。
3. 校验约需数秒（228 MiB 全量 SHA256）；成功后状态变为「模型已就绪」。
4. 模型存放在 app-private `noBackupFilesDir/offline-models/sensevoice-int8/`，
   不参与系统备份，卸载应用即清除。

## 真机验证（110 ZTE A2020U Pro，Android 10 / API 29 / arm64-v8a）

```bash
adb connect 192.168.1.110:16132
adb install -r android/app/build/outputs/apk/offline/debug/app-offline-debug.apk
adb shell ime enable com.capswriter.tkm.ime/.VoiceImeService
adb shell ime set com.capswriter.tkm.ime/.VoiceImeService
adb shell pm grant com.capswriter.tkm.ime android.permission.RECORD_AUDIO
adb shell am start -n com.capswriter.tkm.ime/.HostActivity
# 局域网：在 HostActivity 里填服务端地址/端口/token/证书指纹 -> 保存
# 端侧：点「导入模型」多选 model.int8.onnx / tokens.txt / manifest / sig
# 点击输入框聚焦 -> 面板上切「识别方式」-> 按住「按住说话」-> 松手
adb shell uiautomator dump /sdcard/u.xml   # 读回 EditText 文本
```

局域网模式需要 PC 端开启 v2 并配对（`config_server.py` 的 `v2_*` 段），
证书指纹填 PC 端的 `v2_pairing_cert_fp`。

## 已验证（无真机）

- `sh gradlew :app:assembleDebug` 与 `:app:testDebugUnitTest` 全绿（106 tests）。
- 两个 APK 的权限实测（`aapt dump permissions`）：`offline` 只有 `RECORD_AUDIO`，
  `lan` 有 `INTERNET` + `RECORD_AUDIO`。
- **协议对齐已用真实 PC 端 v2 端点验证**（临时脚本，已回收）：
  用 `core/server/connection/v2_asr.py` 起 WSS 服务端，Android 侧 `SocketManager` 连上去，
  走完 auth → start → chunk → end → final 全流程；
  服务端收到的任务 `samples=64000 dur=4.000s redact=True lang=auto` 与客户端发送一致。
  负路径同样验证：错误 token → 服务端回 `auth_failed`；证书指纹不匹配 → TLS 握手直接拒绝。
- 模型清单签名/验签与 SHA256 校验：`android/tools/model_manifest.py verify` 通过，
  APK 内置公钥与本地公钥逐字节一致。

## 待验证（必须真机）

- `AudioRecord` 实际行为：设备是否支持 16kHz、重采样路径是否被走到、
  `VOICE_RECOGNITION` 源是否可用。
- 运行时权限弹窗（`PermissionActivity`）的实际交互与「拒绝/不再询问」的分支。
- 真机 WSS 连通（Wi-Fi 隔离、自签证书在 Android 上的信任链）。
- 30 秒上限的实时行为、录音期间切走/隐藏面板的竞态。
- 端侧：模型导入（228 MiB 全量 SHA256 耗时）、sherpa-onnx arm64 native 加载、
  实际识别准确率与 RTF / PSS / 功耗、多语言（中英日韩粤）表现。
- 端侧：真机文件系统上 staging 原子移动 / 回滚（人为改坏当前版本后重启校验）。

## 未做（按计划后续批次）

- 独立设置界面（当前用 `HostActivity` 代填服务端配置）、热词、文件转录。
