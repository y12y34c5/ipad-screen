# SS01：把 iPad 变成 Windows 的第二块屏（纯 USB，自研）

不使用 Wi-Fi，不依赖 Duet / Spacedesk / Luna 等商业软件。Windows 端用 DXGI 抓屏 + JPEG 推流，iPad 端用 Swift 收流渲染，数据全程走 USB 数据线里的 usbmuxd 隧道。

- Windows：Python 3.10+（本机验证 3.14 可用）、DXGI Desktop Duplication（dxcam）、OpenCV、pynput
- iPad：Swift + SwiftUI/UIKit、Network.framework、ImageIO、CADisplayLink
- 签名：有 Mac 用 Xcode；没有 Mac 用 GitHub Actions 出未签名 IPA + Sideloadly / AltStore

---

## 1. 整体架构

```
┌──────────────────────────── iPad Air (M3) ────────────────────────────┐
│  SS01.app                                                             │
│  ① NWListener 绑定 127.0.0.1:9000（只监听回环）                        │
│  ② 收到 "SS01" → 读 4 字节大端长度 + JPEG → 后台解码，只保留最新一帧    │
│  ③ CADisplayLink 按屏幕刷新率把帧画到 CALayer.contents（等比 + 黑边）   │
│  ④ touchesBegan/Moved/Ended → 归一化坐标 → 10 字节触控包回传           │
│  ⑤ 每 0.5 秒回一个 10 字节状态包（已收字节数），供 Windows 确认送达     │
└───────────────────────────────▲───────────────────────────────────────┘
                                │  设备内部 127.0.0.1:9000
                                │  usbmuxd 隧道（USB-C 数据线）
┌───────────────────────────────┴───────────────────────────────────────┐
│ Windows 11                                                            │
│  iproxy 9000 9000  ← libimobiledevice，由 server.py 自动拉起          │
│       ▲                                                               │
│       │ 127.0.0.1:9000（server.py 作为 TCP 客户端）                    │
│  server.py                                                            │
│   SetProcessDpiAwareness(2)                                           │
│   dxcam(DXGI) → numpy BGRA → cv2.cvtColor → cv2.resize                 │
│   → cv2.imencode(.jpg, q82) → 4 字节长度 + JPEG                        │
│   TCP_NODELAY / SO_SNDBUF=1MB / 非阻塞发送 / 只保留一帧待发             │
│   内容 hash 去重（静止 1 秒一帧保活）                                   │
│   ← 触控包：pynput 注入鼠标；← 状态包：统计 iPad 实际收到的字节         │
└───────────────────────────────────────────────────────────────────────┘
```

关键点：iOS App 不能直接读写 USB 端点，所以必须由 iPad 端**监听**、Windows 端**主动连接**。usbmuxd 会把 Windows 本地 9000 端口的字节原样送进设备内部的 127.0.0.1:9000。

### 协议

| 方向 | 内容 |
| --- | --- |
| PC → iPad | 连接后先发 4 字节魔数 `SS01`（版本校验） |
| PC → iPad | 每帧：4 字节大端长度 N + N 字节 JPEG 原始数据 |
| iPad → PC | 触控：`1 字节类型(=1) + float32 x + float32 y + 1 字节按键`，共 10 字节，均小端 |
| iPad → PC | 状态：`1 字节类型(=2) + uint64 已收字节数 + 1 字节保留`，共 10 字节，小端 |

坐标是**扣掉黑边后的归一化坐标**（0~1），Windows 再按目标显示器矩形换算成绝对像素。

---

## 2. 参数与性能预算

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--width` | 1600 | 推流宽度；`0` 表示不缩放 |
| `--quality` | 82 | JPEG 质量 |
| `--fps` | 20 | 目标帧率（DXGI 采集节奏） |
| `--monitor` | 0 | 抓第几块屏，阶段三选虚拟屏 |
| `--port` | 9000 | 隧道端口 |

单帧各阶段耗时目标：DXGI 取帧 16ms、cvtColor 2.5ms、缩放到 1600 宽 3.4ms、JPEG 编码 3.7ms。server.py 每 5 秒打印实测均值（取帧在 DXGI 内部线程，打印的是色彩/缩放/编码）：

> 抓屏主路径固定为 DXGI Desktop Duplication。实测 GDI 单帧约 38.7ms，DXGI 约 16.4ms，所以代码里没有任何 GDI / PIL.ImageGrab / mss 兜底路径；`--source test` 只是不抓屏的协议测试源。

```
[23:31:55] 帧率 20.5 fps | 单帧 171 KB | 带宽 3.6 MB/s | 丢帧 10 (+10) | iPad 已收 4.7 MB | 1600px q82 | 色彩 2.7ms 缩放 6.5ms 编码 3.6ms
```

> 静止画面时帧率会明显低于 20，这是**内容去重**在起作用（画面没变就不发，最多 1 秒补一帧保活），带宽会接近 0；拖动窗口/播放视频时才需要满帧，此时丢帧数应保持稳定而不是延迟持续增长。

带宽充足时可用 `--width 2360 --quality 88`，接近 iPad Air 11 寸的物理像素 1:1。带宽不足时程序会自动把宽度降到 1280（见第 8 节）。

---

## 3. 四步部署

### 第 1 步：Windows 安装 iTunes / Apple Devices

1. 安装 Apple 官网版 **iTunes**（推荐）或 Microsoft Store 的 **Apple Devices**。
2. 确认 Windows 服务 `Apple Mobile Device Service` 正在运行：

```powershell
sc query "Apple Mobile Device Service"
# 或在 services.msc 里找到同名服务，启动它
```

3. 用**支持数据传输**的 USB-C 线连接 iPad，解锁 iPad，点“信任此电脑”并输入密码。
4. 纯充电线不行；换线、换 USB 口（优先直连主板 USB 3.x 口，别用无源 Hub）。

> server.py 每次启动都会检测这个服务；没装 iTunes 会给出中文提示，而不是抛异常。

### 第 2 步：在 iPad 上安装 App

两种路径见第 7 节。装好后打开 App，屏幕左上角显示：

```
● 等待电脑连接 · 127.0.0.1:9000
字节计数 0 B（Zero KB）
解码 0 帧 · 0.0 fps · -
```

App 必须**常驻前台**；弹窗、切后台、锁屏都会断开连接（回到前台后 Windows 会自动重连）。

### 第 3 步：启动 iproxy 隧道

已把 iproxy 1.3.24 及依赖 DLL 打包在 `tools/win-x64/`。两种方式：

- **推荐：不用手动启动**。server.py 发现 9000 端口没人监听时，会自动拉起 `tools/win-x64/iproxy.exe 9000 9000`。
- 手动启动（排查问题时）：

```powershell
cd tools\win-x64
.\iproxy.exe 9000 9000
```

若提示 `no device found`，按第 9 节排查。

### 第 4 步：启动 Windows 推流服务

```powershell
cd <项目目录>
python -m pip install -r requirements.txt
start.bat --probe            # 先做阶段一
start.bat                    # 阶段二：默认 1600 / q82 / 20fps
```

没有 `start.bat` 时等价于：

```powershell
python server.py --probe
python server.py --width 1600 --quality 82 --fps 20 --monitor 0
```

其他常用命令：

```powershell
python server.py --list-monitors          # 看显示器索引和坐标
python server.py --bench                  # 只做吞吐自测
python server.py --source test            # 不抓屏，用测试图案验证协议
python server.py --monitor 1              # 抓第 2 块屏（虚拟显示器）
python server.py --region 2560 0 5120 1600  # 按绝对像素区域抓
python server.py --no-touch               # 关闭鼠标注入
```

---

## 4. 阶段一：只验证隧道

1. iPad 打开 App，停在“等待电脑连接”。
2. Windows 执行：

```powershell
cd <项目目录>
start.bat --probe
```

3. 期望输出：

```
[23:29:03] 检测到 127.0.0.1:9000 已被监听，假定 iproxy 已在运行
[23:29:03] 已连接 127.0.0.1:9000
[23:29:03] 阶段一：已发送 1000 字节。
[23:29:04] 阶段一通过：iPad 确认收到 1000 字节（当前计数 1000）。
```

4. iPad 左上角应为 `字节计数 1000 B`。

**成功判据：iPad 上的计数变成 1000。** 如果 Windows 说“没有回传状态包”，说明 iPad 根本没连上，先解决隧道，不要进入阶段二。

> 计数是“本次连接”的累计值。每次重连会从 0 开始。

---

## 5. 阶段二：实时镜像

```powershell
start.bat --width 1600 --quality 82 --fps 20
```

server.py 会自动：

1. 发送 `SS01` 握手；
2. 首次连接做一次 200 帧 × 500KB 的吞吐自测（可 `--skip-bench` 跳过）；
3. 用 DXGI 抓主屏，编码推流；
4. 每 5 秒打印帧率 / 单帧 KB / MB/s / 丢帧 / iPad 已收；
5. 处理 iPad 回传的触控（默认开启鼠标注入）；
6. 断开后 1 秒自动重连。

iPad 端表现：

- 画面等比居中，左右或上下留黑边；
- 单指按下/拖动会移动 Windows 鼠标，抬起相当于松开左键；
- 触摸黑边不会误点电脑画面。

延迟优化已内置：`TCP_NODELAY`、`SO_SNDBUF=1MB`、非阻塞发送、待发缓冲区未清空时直接丢新帧（绝不排队）、iPad 端只解码最新帧、CADisplayLink 按屏幕刷新率取帧。

---

## 6. 阶段三：做成真扩展屏（不是镜像）

1. 安装虚拟显示器驱动，二选一：
   - **Parsec VDD**（推荐，安装简单）：https://github.com/parsec-cloud/parsec-vdd
   - **IddSampleDriver**（微软 IDD 示例，需要 WDK 编译 + 测试签名）：https://github.com/roshkins/IddSampleDriver
2. 安装后在 **设置 → 系统 → 显示** 里会多出“显示器 2”，把多显示器模式设为 **扩展**。
3. 给这块虚拟屏设置分辨率（建议 1600×1000 或 2360×1640），缩放建议 100%，减少坐标换算误差。
4. 枚举并确认索引：

```powershell
python server.py --list-monitors
```

```
[0] 2560x1600  原点=(0, 0)  [主屏]
[1] 2360x1640  原点=(2560, 0)
```

5. 只抓虚拟屏：

```powershell
start.bat --monitor 1 --width 1600 --quality 82 --fps 20
```

6. 验收：Windows 显示设置里确实出现“显示器 2”；鼠标能从主屏移到虚拟屏；在虚拟屏上打开的窗口只出现在 iPad 上。

> `--monitor` 的顺序来自 `EnumDisplayMonitors`，通常与 DXGI 输出顺序一致。如果发现抓错了屏，用 `--list-monitors` 的坐标配合 `--region` 指定绝对区域，或在显示设置里调整主副屏顺序后重试。

---

## 7. 构建与签名

工程在 `iPadScreen/`，用 XcodeGen 描述（`project.yml`），源码在 `iPadScreen/Sources/`。

### 7a. 有 Mac：Xcode 真机调试

```bash
brew install xcodegen
cd iPadScreen
xcodegen generate
open iPadScreen.xcodeproj
```

在 Xcode：

1. Target → Signing & Capabilities，选择自己的 Team；
2. 把 `PRODUCT_BUNDLE_IDENTIFIER` 改成唯一值（例如 `com.你的名字.ipadscreen`，也可直接改 `project.yml` 后重新 generate）；
3. 选中 iPad 真机，Run。

### 7b. 没有 Mac：GitHub Actions + 免费签名

1. 把整个项目推到 GitHub（包含 `.github/workflows/build-unsigned-ipa.yml`）。
2. 打开仓库 **Actions → Build unsigned IPA → Run workflow**。
3. 等 macOS runner 编译完成，下载 artifact `iPadScreen-unsigned-ipa`（内含 `iPadScreen-unsigned.ipa`）。
4. 在 Windows 上安装 **Sideloadly** 或 **AltStore**：
   - Sideloadly：连 iPad，拖入 IPA，填免费 Apple ID，Start；
   - AltStore：用 AltServer 把 AltStore 装到 iPad，再用 AltStore 安装 IPA。
5. iPad 首次运行需信任开发者：
   - iOS 16+：**设置 → 隐私与安全性 → 开发者模式**，打开并重启；
   - **设置 → 通用 → VPN 与设备管理**，信任你的 Apple ID 证书。
6. 免费 Apple ID 签名的 App **有效期 7 天**，到期需重新签名。AltStore 可以在同一 Wi-Fi 下自动续签；续签只影响安装，画面数据仍然走 USB。

> 构建命令使用 `CODE_SIGNING_ALLOWED=NO`，产出的是未签名 IPA，Sideloadly/AltStore 会重新签名。若安装时报 bundle id 冲突，修改 `project.yml` 里的 `PRODUCT_BUNDLE_IDENTIFIER` 后重新 push。

App 不需要任何特殊 entitlement，普通 App 权限即可监听本地端口。

---

## 8. 吞吐自测（必须先测再定分辨率）

内置命令：

```powershell
start.bat --bench
```

行为：连接后先发 `SS01`，然后连续发送 **200 帧 × 500KB** 假数据（帧格式与真实帧一致），同时读取 iPad 回传的状态包，确认这些字节真的被 iPad 消费，而不是只进了本机缓冲区。

判据：

- **≥ 15 MB/s**：可用默认 `--width 1600 --quality 82`，也可尝试 `--width 2360 --quality 88`；
- **< 15 MB/s**：默认宽度自动降到 **1280**，并打印原因。这是硬规则，不靠感觉定分辨率。

正式推流第一次连接时会自动跑一次自测（只跑一次，避免每次重连都传 100MB）；不想跑加 `--skip-bench`。

---

## 9. 五个最常见故障

| # | 现象 | 原因 | 处理 |
| --- | --- | --- | --- |
| 1 | iPad 一直“等待电脑连接”，server 反复打印连接失败 | USB 链路没通：iTunes/服务没装、iPad 没信任、线材是纯充电线、App 不在前台 | 按第 3 节四步检查；`sc query "Apple Mobile Device Service"`；解锁 iPad 重新插拔并点信任；换数据线/换 USB 口；确保 App 前台 |
| 2 | iproxy 报 `no device found` 或启动即退出 | Apple Mobile Device Service 未运行 / 设备未被 usbmuxd 识别 | 安装 Apple 官网 iTunes；`net start "Apple Mobile Device Service"`；重新插拔；确认 iPad 已解锁并信任；换支持数据传输的线 |
| 3 | 端口 9000 被占用 / 连接行为异常 | 上次的 iproxy 没退、其他程序占用 9000 | `netstat -ano \| findstr :9000` 找到 PID，`taskkill /PID <pid> /F`；或改用 `--port 9001`，同时让 iPad 端改监听端口（需重新编译） |
| 4 | 拖动窗口时延迟越来越大、掉帧持续增长 | 发送端在排队，或链路带宽不足（USB 2.0 口/劣质线/Hub） | 本程序已做“只保留一帧、不排队”，仍出现请先 `--bench`；低于 15MB/s 用 `--width 1280 --quality 75`；换 USB 3.x 口和线；关闭占用带宽的程序 |
| 5 | 鼠标点击位置偏移（尤其 150% 缩放） | 进程不是 Per-Monitor DPI Aware，或抓错了屏/区域 | server.py 启动第一件事已调用 `SetProcessDpiAwareness(2)`；核对 `--list-monitors` 与 `--monitor`；扩展屏场景下确认虚拟屏坐标和 `--region`；虚拟屏缩放设为 100% |

额外：App 打开后 7 天打不开，是免费签名过期，重新用 Sideloadly/AltStore 签一次（见 7b）。

---

## 10. 实现要点与已知坑对照

| 要求 | 实现位置 |
| --- | --- |
| 先验证隧道，不急着写界面 | `--probe` + iPad 左上角字节计数；App 同时具备阶段二界面 |
| DXGI 抓屏，不用 GDI/PIL/mss | `DxgiCapture` 使用 dxcam，`get_latest_frame()` |
| 编码链路顺序 | `Encoder.encode`：`cvtColor(BGRA2BGR) → resize(INTER_AREA) → imencode(.jpg)` |
| 150% 缩放坐标正确 | 进程启动即 `SetProcessDpiAwareness(2)` |
| 帧协议 + SS01 | `MAGIC`、`FRAME_LEN = ">I"`；iPad `FrameParser` 先扫描魔数再做长度分帧 |
| TCP_NODELAY / 1MB 发送缓冲 | `prepare_socket` |
| 背压不排队 | `StreamSession.pending`：只有缓冲清空才编码新帧；未清空时新帧被 `LatestSlot` 覆盖 |
| 内容去重 + 1 秒保活 | JPEG BLAKE2b hash；相同且距上次发送 <1s 则跳过 |
| iPad 只解码最新帧 | `FrameDecoder` 覆盖式 `latest`，串行队列 drain |
| CADisplayLink 渲染 | `VideoCanvasView.tick` 设置 `CALayer.contents`，`contentsGravity = .resizeAspect` |
| 常亮 | `UIApplication.shared.isIdleTimerDisabled = true` |
| 触摸回传 10 字节 | `TouchPacket` + `touchesBegan/Moved/Ended` |
| pynput 注入 | `TouchInjector` |
| 自动拉起 iproxy / 检测服务 | `ensure_tunnel`、`check_apple_service` |
| 断开 1 秒重连 | server 外层重连循环；iPad 的 NWListener 常驻，等待新连接 |
| 端口占用友好提示 | `port_in_use` + 中文提示，不抛 traceback |
| PowerShell ASCII | 没有 `.ps1`；`start.bat` 全 ASCII，运行时 `chcp 65001` 让 Python 中文正常显示 |

调试技巧：

- 没有 iPad 也想验证 Windows 管线：`python server.py --source test --no-iproxy --skip-bench`
- 想在本机自测协议：任何监听 9000 的 TCP 程序都能收到 `SS01 + 长度 + JPEG`。
- 需要看更细的日志：`--verbose`。

---

## 11. 验收清单

| 验收项 | 操作 | 通过标准 |
| --- | --- | --- |
| 阶段一 | `start.bat --probe` | iPad 计数 1000，Windows 打印“阶段一通过” |
| 阶段二 | `start.bat` + iPad 看画面 | 实时显示；拖动窗口延迟不累积；帧率接近 20fps |
| 静止带宽 | 画面不动观察日志 | 帧率下降、带宽接近 0，但 1 秒内仍有保活帧 |
| 阶段三 | 装 VDD → 扩展 → `--monitor 1` | 显示设置出现显示器 2，窗口可拖到 iPad 屏 |
| 拔插重连 | 拔线 2 秒再插回 | Windows 1 秒重试，iPad 恢复画面，无需重启任何程序 |

延迟建议这样量：电脑上全屏打开一个带毫秒的时钟网页，用手机 240fps 慢动作同时拍电脑和 iPad，数两边的毫秒差；或在 iPad 上快速拖动窗口，观察是否“跟手不追帧”。本程序的设计目标是把排队延迟压到 0，而不是单纯堆帧率。

---

## 12. 文件清单

```
server.py                          Windows 推流 / 探针 / 自测 / 触控注入
requirements.txt                   numpy opencv-python dxcam pynput
start.bat                          一键安装依赖并启动（ASCII）
README.md
tools/win-x64/iproxy.exe           iproxy 1.3.24 + usbmuxd/plist/getopt/vcruntime DLL
tools/README.txt                   来源与许可说明
.github/workflows/build-unsigned-ipa.yml
iPadScreen/project.yml             XcodeGen 工程描述
iPadScreen/Info.plist
iPadScreen/Sources/iPadScreenApp.swift
iPadScreen/Sources/ContentView.swift       HUD + 状态/字节计数
iPadScreen/Sources/TunnelServer.swift      NWListener、协议、状态/触控回传
iPadScreen/Sources/FrameDecoder.swift      最新帧解码 + FrameStore
iPadScreen/Sources/VideoCanvasView.swift   CALayer 渲染 + 触摸归一化
```
