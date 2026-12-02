# CapsWriter TKM — Android 输入法（D1 + E）

原生 Android `InputMethodService`。D1 验证**确定性提交契约**；E 批接入**端侧离线识别**
（sherpa-onnx + SenseVoiceSmall int8），API 与模型完全分离。

## 当前能力

### D1 提交契约

- 原生 IME：`VoiceImeService`，`BIND_INPUT_METHOD` + `android.view.im` 元数据，系统设置可启用。
- 一次提交：主线程对当前编辑器调用一次 `InputConnection.commitText(text, 1)`，检查返回值；
  失败只预览、不自动重试，避免重复上屏。
- 守卫：
  - 编辑器代次：`onStartInput` 递增代次，`onFinishInput`/`onFinishInputView` 失效旧代次；
    旧代次的提交被拒绝。
  - 密码框：`TYPE_TEXT_VARIATION_PASSWORD/VISIBLE_PASSWORD/WEB_PASSWORD` 不提交。
  - `IME_FLAG_NO_PERSONALIZED_LEARNING` 不提交。
- `HostActivity`：仅用于真机/adb 验证的宿主输入框（可切密码框），不参与生产流程。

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
# 点击输入框聚焦 -> 点「演示提交」验证 D1；点「本地识别」开始/结束录音验证 E
adb shell uiautomator dump /sdcard/u.xml   # 读回 EditText 文本
```

D1 已验证：

- 普通输入框：提交「测试语音输入」成功上屏。
- 密码框（`--ez password true`）：拒绝提交，零上屏。

E 批待真机验证（本机无设备/无 GPU 运行时）：

- 模型导入耗时、推理 RTF / PSS / 功耗（110 真机）。
- 实际识别准确率与多语言（中英日韩粤）表现。
- 录音/识别期间切换编辑器或失焦：结果必须丢弃（逻辑已实现，需人工竞态验证）。

## 未做（按计划后续批次）

- LAN v2 WSS 配对（D2；`lan` flavor 已预留 INTERNET）。
- 正式录音交互（按住说话、电平、音频焦点）、设置界面、热词、文件转录。
