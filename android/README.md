# CapsWriter TKM — Android 输入法（D1）

原生 Android `InputMethodService`，最小语音输入骨架。当前版本只验证**确定性提交契约**，
识别后端（LAN v2 / 端侧 sherpa-onnx）在 D2/E 接入，复用同一提交路径。

## 当前能力（D1）

- 原生 IME：`VoiceImeService`，`BIND_INPUT_METHOD` + `android.view.im` 元数据，系统设置可启用。
- 一次提交：主线程对当前编辑器调用一次 `InputConnection.commitText(text, 1)`，检查返回值；
  失败只预览、不自动重试，避免重复上屏。
- 守卫：
  - 编辑器代次：`onStartInput` 递增代次，`onFinishInput`/`onFinishInputView` 失效旧代次；
    旧代次的提交被拒绝。
  - 密码框：`TYPE_TEXT_VARIATION_PASSWORD/VISIBLE_PASSWORD/WEB_PASSWORD` 不提交。
  - `IME_FLAG_NO_PERSONALIZED_LEARNING` 不提交。
- `HostActivity`：仅用于真机/adb 验证的宿主输入框（可切密码框），不参与生产流程。

## 构建

工具链（本机 `S:\apps\android-toolchain`，不写入系统 PATH）：

- JDK 17（Temurin）
- Android SDK：build-tools 34.0.0、platforms;android-34、platform-tools
- Gradle 8.9

```bash
cd android
export JAVA_HOME="S:/apps/android-toolchain/jdk/jdk-17.0.21.1+2"
export ANDROID_HOME="S:/apps/android-toolchain/sdk"
"/s/apps/android-toolchain/gradle/gradle-8.9/bin/gradle" :app:assembleDebug
```

产物：`android/app/build/outputs/apk/debug/app-debug.apk`

依赖走阿里云 Maven 镜像（`settings.gradle.kts`），因为本机/校机直连 `dl.google.com` 不通。

## 真机验证（110 ZTE A2020U Pro，Android 10 / API 29 / arm64-v8a）

```bash
adb connect 192.168.1.110:16132
adb install -r app-debug.apk
adb shell ime enable com.capswriter.tkm.ime/.VoiceImeService
adb shell ime set com.capswriter.tkm.ime/.VoiceImeService
adb shell am start -n com.capswriter.tkm.ime/.HostActivity
# 点击输入框聚焦 -> 点击 IME 面板「演示提交」
adb shell uiautomator dump /sdcard/u.xml   # 读回 EditText 文本
```

已验证：
- 普通输入框：提交「测试语音输入」成功上屏。
- 密码框（`--ez password true`）：拒绝提交，零上屏。

待验证（需 instrumentation 或人工竞态）：
- 提交瞬间切换编辑器/失焦的代次守卫（逻辑已实现，未做自动化竞态注入）。
- 录音采集、LAN v2、端侧识别：D2/E。

## 未做（按计划后续批次）

- 录音（`AudioRecord`）、麦克风权限流程、`RECORD_AUDIO` 运行时请求。
- LAN v2 WSS 配对、端侧 sherpa-onnx + SenseVoice。
- 设置界面、热词、文件转录。
