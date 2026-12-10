# MessApp

MessApp 是常駐 macOS 狀態列的開發背景程序記憶體清理工具。點擊圖示即可掃描目前使用者的開發程序，查看記憶體用量，並個別勾選要關閉的項目。

## 功能與操作

點擊狀態列的記憶體晶片圖示（`memorychip`）展開清單並開始掃描。清單依記憶體用量由大到小排列，每列顯示項目名稱、PID 或群組程序數量、記憶體用量和狀態。

- 勾選個別項目，即可指定要關閉的程序。
- 尚未勾選任何項目時，按 **選取待機** 一次勾選所有「待機」項目。
- 按 **清除選取** 清除目前的所有勾選。
- 按 **重新整理** 清除勾選並重新掃描。
- 按 **關閉已勾選** 關閉選取的項目並更新清單。若有程序未能關閉，介面會顯示原因。
- 按 **結束** 離開 MessApp。

| 狀態 | 判定方式 |
| --- | --- |
| 運作中 | 有程序正在執行（`R`）或等待 I/O（`U`），CPU 或磁碟活動達到門檻，或項目含活躍的 Gradle Worker 或前景建置程序。 |
| 待機 | 程序仍存活，活動度低。 |
| 停止 | 項目中的所有程序皆已暫停（`T`）或處於殭屍狀態（`Z`）。 |

## 偵測項目與保護機制

| 類別 | 偵測項目 | 關閉方式 |
| --- | --- | --- |
| Android 模擬器 | Android Emulator 與符合條件的輔助程序 | 已知連接埠且 ADB 可用時，使用 `adb -s emulator-<port> emu kill`。其餘情況使用 `SIGTERM`，必要時升級為 `SIGKILL`。 |
| iOS 模擬器 | iOS Simulator、Simulator.app，以及沒有模擬器程序時的 CoreSimulator Services | 已辨識裝置的模擬器使用 `simctl shutdown <UDID>`。Simulator.app、CoreSimulator Services 和無法辨識裝置的模擬器使用 `SIGTERM`。 |
| JVM 開發程序 | Gradle Daemon、Gradle Worker、Gradle CLI、Kotlin Daemon、JetBrains Build Server、Maven、獨立 Java 程序 | 使用 `SIGTERM`。 |
| ADB 伺服器 | ADB Server | 已辨識本機 TCP 端點且 ADB 可用時，使用 `adb kill-server`。其餘情況使用 `SIGTERM`。 |
| Godot | 帶有編輯器 PID 或遠端除錯參數的遊戲執行實例，包含編輯器關閉後仍存活的實例 | 使用 `SIGTERM`。 |
| 其他開發工具 | Watchman、JavaScript 開發伺服器、SourceKit、Xcode Previews、Colima、Lima、Podman、Docker VM | 使用 `SIGTERM`。 |

工具指令未能關閉程序時，MessApp 會嘗試送出 `SIGTERM`。JavaScript 開發伺服器依支援的套件入口或全域執行檔路徑辨識，包含 Metro、`react-native start`、Vite 開發與預覽伺服器、Webpack 開發伺服器與監看模式、`next dev`、Turbopack 和 Storybook。

MessApp 只處理目前使用者的程序，並排除自身、常見 IDE、終端機、AI CLI、`node_repl` 及一般非開發伺服器的 Node.js 程序。送出訊號前會核對程序擁有者、PID 的啟動時間，以及已知的可執行檔路徑。

### 工具搜尋順序

- `adb` 依序從 `$ANDROID_HOME/platform-tools/adb`、`$ANDROID_SDK_ROOT/platform-tools/adb`、`~/Library/Android/sdk/platform-tools/adb` 和 `PATH` 尋找。
- `simctl` 依序從 `$DEVELOPER_DIR/usr/bin/simctl`、`/Applications/Xcode.app/Contents/Developer/usr/bin/simctl` 和其他 `/Applications/Xcode*.app` 內的相同位置尋找，最後使用 `xcrun simctl`。

## 環境需求與快速開始

需要 macOS 14 以上與 Swift 6 工具鏈。執行 `swift test` 需要含 XCTest 的完整 Xcode。

以下指令均在 `mess-app/` 目錄執行。

| 操作 | 指令 |
| --- | --- |
| 打包並以 ad-hoc 方式簽署 app | `./scripts/build-app.sh` |
| 打包後立即開啟 | `./scripts/build-app.sh --open` |
| 開啟已打包的 app | `open dist/MessApp.app` |
| 直接啟動開發版 | `swift run MessApp` |
| 在終端機唯讀掃描 | `swift run MessApp --scan` |
| 編譯 | `swift build` |
| 使用 Xcode 工具鏈執行測試 | `DEVELOPER_DIR=/Applications/Xcode.app/Contents/Developer swift test` |

`--scan` 會將掃描結果輸出至終端機後結束。已打包的版本也可執行 `dist/MessApp.app/Contents/MacOS/MessApp --scan`。

## 目錄結構與擴充偵測器

| 路徑 | 內容 |
| --- | --- |
| `Sources/MessCore` | 程序掃描、偵測器與關閉機制。 |
| `Sources/MessApp` | 狀態列介面與命令列入口。 |
| `Tests/` | 偵測、關閉機制與介面狀態的測試。 |
| `scripts/build-app.sh` | 將 release 版本打包為 `dist/MessApp.app`。 |

在 `Sources/MessCore` 實作 `WasteDetector`。在 `detect(in:using:)` 中從 `ProcessSnapshot` 找出符合的程序，建立 `WasteItem` 並指定關閉方式。再將新偵測器依優先順序加入 `DetectorRegistry`。較早註冊的偵測器會先認領對應的 PID。
