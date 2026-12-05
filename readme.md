# CapsWriter-TKM

> **[HaujetZhao/CapsWriter-Offline](https://github.com/HaujetZhao/CapsWriter-Offline) 的 fork。**
>
> 上游支持什么、怎么装、为什么好用——都去看上游。本 README 只记录
> **这个 fork 与上游的差异**。上游靠手动 merge 跟上，不设自动同步。

分叉自上游 `2b6bbd2`（2026-11 前后）。上游整体 MIT；本 fork 新增代码以
AGPL-3.0 发布，上游代码的 MIT 声明保留在
[THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md)。

---

## 一、新增：两路识别引擎

上游四路（Paraformer / SenseVoice / Fun-ASR-Nano / Qwen3-ASR）照旧，
本 fork 加了两路，用同一个 `ServerConfig.model_type` 切换，客户端、角色、
文件转录都不变。两路**都不支持服务端热词**（`hot-server.txt`），客户端的
`hot.txt` / `hot-rule.txt` 照常。

| 引擎 | `model_type` | 格式 | 显卡 | 实测 RTF（RTX 4060 Laptop） |
|---|---|---|---|---|
| FireRedASR2-AED | `firedasr_onnx` | ONNX（f32 编码器 + int8 解码器） | CUDA | 0.235 |
| Qwen3-ASR-1.7B | `crispasr_qwen3` | GGUF q8_0，常驻 HTTP 服务 | CUDA | 0.178~0.189 |

- `firedasr_onnx` 的推理链（FireRedVAD → AED 贪心 → FireRedPunc）取自
  [takomitkm/High-Accuracy-Offline-ASR](https://github.com/takomitkm/High-Accuracy-Offline-ASR)
  的 `gpu` 分支，随仓库放在 `core/server/engines/firedasr_onnx/chain/`。
- `crispasr_qwen3` 走 [CrispStrobe/CrispASR](https://github.com/CrispStrobe/CrispASR)
  常驻服务，HTTP 端点优先 `/v1/audio/transcriptions`，缺失时回退 `/inference`。
- 两路的模型与二进制**都不入库**，外部必需文件合计 ≈7.39 GB。
- **必须用 `python start_server.py` 从源码启动**——打包 exe 不含这两路代码。

部署步骤、环境变量、实测数字、排查全部见
[docs/引擎扩展-FireRed与CrispASR.md](docs/引擎扩展-FireRed与CrispASR.md)。

**每次 merge 上游后跑一次**：

```bash
python check_fork_engines.py
```

只做接线校验、不加载模型，第一时间发现上游改动打断了这两路。

---

## 二、新增：可靠性审查（PR #1–#15）

上游没有对应改动。全部在客户端与服务端热路径上，八套回归测试在 CI 里跑
（`unbound-check.yml`）。按批列出；后面那张表是真机实跑抓出来的真 bug。

### 数据保护（原 P0-1 / P0-3）

- 识别协议加 `status` / `code`：**空结果、引擎错误、`no_input`/`no_speech`/
  `no_text`/`cancelled` 都不许打字、回车、调 LLM、生成日记**
- 首个不可恢复错误后该任务锁定，迟到片段一律丢弃
- 文件转录输出改为**唯一子目录内原子发布**，不再原地半写文件

### 会话与 IO（原 B / P0-2 / P0-4）

- 录音过阈值后块拼接 + 抗混叠下采样，替代原来的 `data[::3]`
- `TaskBuffer.pop` 改成最老 session 优先，消除饿死
- `pending_tasks` + `tombstone` 实现 **at-most-once 终态交付**：迟到、
  重复、串窗的一律不交付
- 只有端口状态信号才有静音上报，不再把普通静音误判成设备失效

### 引擎生命周期（原 C / P1-3 / P1-4）

- `check_model` 按 `FireRedOnnxArgs` 生效配置判缺件，而不是硬编码路径
- worker reader 用局部变量绑定当前代次进程，restart 后不再读到旧值
- `/health` 必须 `status=ok` + 非空 backend 才算就绪，"能解 JSON 就行"作废

### 会话 deadline / 取消 / 断线（B2）

- 全部预算走**单调钟**（`time.monotonic()`），校时 / NTP 回拨不放大预算
- 分层：连接 5 s、单帧上传 3 s、松手→终态 30 s、解码停滞 15 s、回执停滞 60 s
- 取消 / 超时 / 断线**立即**撤销所有权，"等迟到结果再丢"这条路径没有了
- 一次发送失败即终结整个尝试，不续发、不接旧段

### CrispASR HTTP 客户端（C2）

- 端点迁移（见上文引擎表）
- **不自动重发 POST**：超时 / 响应中断一律当"结果不明"，永不自动重发
  同一请求——服务端可能已经算过这笔算力
- 显式重试只覆盖"建连未发出"和 503，1 / 2 / 4 s 退避，最多 3 次

### Android 输入法（D1 / D2 / E）

```
手机                          电脑
┌──────────────┐            ┌─────────────────────┐
│ 按住说话      │            │ 6017 WSS            │
│ AudioRecord  │──f32le────→│ FireRed 引擎(3.3GB) │
│ 分块上传      │            │ 识别                │
│ commitText   │←──final────│                     │
└──────────────┘            └─────────────────────┘
```

一个 `backend` flavor 维度，两套代码：

| flavor | 模型 | 依赖 | 权限 |
|---|---|---|---|
| `lan` | 电脑上（手机只录音 + 上传） | 同网段 + 配对 token + 证书指纹 | INTERNET + RECORD_AUDIO |
| `offline` | 手机上（SenseVoice int8，228 MB） | 无 | 仅 RECORD_AUDIO |

- `capswriter-asr.v2` 子协议：握手即认证、seq 严格递增、单连接单任务、
  终态 at-most-once、结果硬上限；服务端与客户端各一套实现
- 自带最小 RFC 6455（`WebSocketCodec` / `WsHandshake`），零第三方依赖
- 证书指纹固定（SHA-256），不依赖系统 CA，也因此不校验主机名
- 录音栈只有一套：采样率回退 → 8 阶低通重采样 → 质量分类 → 30 s 上限
- 提交契约 `CommitGuard`：代次 / 密码框 / `IME_FLAG_NO_PERSONALIZED_LEARNING`，
  一次提交，失败不重试，会话失效即丢弃迟到结果
- 模型安装器：SAF 导入 → RSA 验签清单 → 逐文件 SHA256 → staging →
  原子切换当前版本，损坏自动回滚上一版

D2 与 E 各自重写过同一个 `VoiceImeService`，合并时做的是**真正的双后端合并**
（录音单栈 + 识别二选一），不是二选一覆盖。

### 剩余批次收口（PR #16，2026-12-05）

- **P0-2 录音持久化**：UUID `.pcm.part` 流式落盘 + 每秒 fsync 检查点 + 原子元数据；异常退出后启动扫描恢复可播放 WAV（只导出与元数据一致、按帧对齐的样本）
- **P0-4 窗口所有权**：录音开始时记录窗口签名 `(hwnd, 进程名)`；送字前复核，焦点变了只预览、不打字/不回车/不调 LLM/不写日记；自动回车在延迟结束前再查一次；剪贴板只在不覆盖用户新内容时还原
- **P1-1 连接隔离**：服务端会话/缓冲/失败锁全部按 `(socket_id, task_id)` 分键；v1 每帧严格校验（source、1–60 s 分段、overlap、base64、float32 有限），单连接单在飞任务，`max_size=8 MiB`
- **P1-2 设备索引**：用枚举到的 PortAudio 索引创建 `InputStream`，不再让系统默认被二次解析
- **P1-3 进程所有权**：Windows Job Object + `KILL_ON_JOB_CLOSE`，父进程崩溃由内核回收整棵子树；不再靠 pid 文件 + 镜像名猜
- **P1-4 能力上报**：`logs/runtime.json` + v2 `start_ack` 里区分 requested/effective 引擎与设备、语言、`timestamp_quality`（none/estimated/aligned）
- **P2 打包**：`copytree` 取代 `mklink /j`；ZIP 带 `.sha256` + `manifest.json`；CI 解压到干净目录校验 SHA256 与文件结构

定向回归 `tests/hardening_regressions.py` 已接入 CI；另有三份不进 CI 的真机验收脚本：
`tests/p04_windows_field_acceptance.py`（真实 Tk 双窗口 + 真实 Win32 剪贴板）、
`tests/real_crisp_acceptance.py` / `tests/real_ffmpeg_acceptance.py`（真实二进制/系统程序）。
执行位置如实记录：
- 断电恢复（P0-2）在校机 QEMU Debian 客户机实跑，`taskkill /F` 模拟断电，PASS
- 真实 CrispASR / FFmpeg 验收在校机 Windows 实跑（修好 UCRT/VC 运行库 + 自带 openblas；
  Crisp CPU 后端 + q4_k，FFmpeg 9.0.2），均 PASS
- P0-4 双窗口/自动回车/剪贴板验收在**本机** Windows 实跑（P04_FIELD_OK 3/3，真实 HWND
  + 真实 Win32 剪贴板）。校机尝试失败并留证：校机仅剩断开状态的用户会话（Session 2/3/4
  均 Disconnected，console Session 1 无登录用户），`/IT` 交互任务能创建 Tk 窗口并取得
  真实 HWND，但 `GetForegroundWindow()` 恒为 0、`SetForegroundWindow` 始终失败（三个
  Alt 键绕法 + 轮询重试均无效），焦点交叉与自动回车两项无法在校机执行，仅剪贴板用例
  在校机 PASS（1/3）。焦点类验收需要真实交互桌面，此环境不存在。QEMU Windows 客户机
  路线也已穷尽（PE 内存系统/空间不足、golden 镜像 64 GB 摊平超出剩余磁盘、自制探针不
  构成脚本 3/3）。**用户已明确豁免 P0-4 在本机执行**（2026-12-06），故该项以本机
  P04_FIELD_OK 3/3 为最终验收结果。

### 真机实测抓到的真 bug

| 症状 | 根因 |
|---|---|
| v2 端点从未接进服务端 | 测试直接实例化端点所以全绿，真实服务端不监听 `v2_port` |
| `config_local.yaml` 写 `v2_enabled` 无效 | 那 9 个字段是裸类属性，没走 `_local_scalar` |
| v2 任务全被丢弃 | 未注册进跨进程 `sockets_id`，被当断连客户端 |
| IME 面板不显示 | 默认 `onEvaluateInputViewShown()` 遵守了硬件键盘判定 |
| **一帧音频都采不到** | `stop()` 先 `release()` 后 `join()`，打断了阻塞中的 `read()` |

---

## 三、新增：CI（5 个 workflow，全部 fork 自加）

| workflow | runner | 干什么 |
|---|---|---|
| `unbound-check.yml` | ubuntu | Pyright 未绑定变量 + 八套回归 |
| `android.yml` | ubuntu | 两 flavor 各 137 个 JVM 单测 + `assembleDebug` |
| `windows-package.yml` | windows | PyInstaller 打包 + dist 树 / ZIP 冒烟断言 |
| `macos-smoke.yml` | macos-latest | macOS 适配冒烟（路径过滤，10x 计费受限触发） |
| `release.yml` | windows | 手动触发的发布构建 |

`windows-package.yml` 在 CI 实测：`internal/` 326.7 MB、ZIP 6125 条目。
路径过滤做过 A/B 验证：改 `readme.md` 不触发，改 macOS 相关文件才触发。

---

## 四、上游同步

**手动 merge，不设自动同步。** 命令与冲突约定见
[docs/引擎扩展-FireRed与CrispASR.md](docs/引擎扩展-FireRed与CrispASR.md) §6。

merge 后依次跑：

```bash
python check_fork_engines.py          # 两路引擎接线
for t in tests/*_regressions.py; do python $t; done
```

---

## 五、本 fork 特有文件

```
config_local.yaml                  本地配置（不入库：v2_* / FireRed 路径）
check_fork_engines.py              上游 merge 后的接线校验
tests/*_regressions.py             八套定向回归
.github/workflows/*.yml            五个 CI workflow
android/                           双后端 IME
docs/引擎扩展-FireRed与CrispASR.md 新增引擎 + 上游同步的权威文档
```

---

## 许可

- 上游代码：MIT（见 [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md)）
- 本 fork 新增：**AGPL-3.0**（含本 fork 的 Python 改动、Android 工程、
  全部 CI workflow 与测试）
- `firedasr_onnx` 引擎涉及的第三方组件：见
  `core/server/engines/firedasr_onnx/chain/THIRD_PARTY_NOTICES.md`

原版的安装、快速开始、常见问题、平台支持、功能介绍请直接看
[上游 README](https://github.com/HaujetZhao/CapsWriter-Offline)。
