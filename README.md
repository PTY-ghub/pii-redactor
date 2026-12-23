# pii-redactor — 本地离线 PDF 与图片一键脱敏工具

- 创建日期：2026-12-11
- 定位：面向向 AI Agent 上传素材前进行本地预处理的全离线 Windows 个人敏感信息（PII）脱敏工具。
- 开源协议：**GNU Affero General Public License v3.0（AGPL-3.0-only）**，详见 [LICENSE](LICENSE) 与 [THIRD_PARTY_LICENSES.txt](THIRD_PARTY_LICENSES.txt)。
- 主脱敏引擎：纯本地 Python 3.10.11 离线管线（`PyMuPDF` + `rapidocr-onnxruntime` + `OpenCV/FaceDetectorYN` + `zxing-cpp` + `pillow-heif` + `Pillow` + `PySide6-Essentials`），支持原生/扫描/混合 PDF 及 `JPG/JPEG/PNG/BMP/WebP/HEIC/HEIF/TIFF/TIF`，提供 **v1.3 Windows 11 清透冰玻（Clear Liquid Glass）Qt Quick / D3D11 桌面工作台**（实时 48%–92% 玻璃通透度调节 + Win11 原生 DWM Acrylic）、无白闪侧边/吸顶自适应悬浮岛（`QWindow.setMask` 跨进程点击穿透）、内置零留痕截屏即脱敏、密码锁加密词库与无头 CLI 双入口。
- 人工复核补涂工具：[Stirling-Tools/Stirling-PDF](https://github.com/Stirling-Tools/Stirling-PDF) `v3.5.0` Windows 桌面版（仅用于 `output/_review_needed/` 高风险复核件人工补涂）。

## 普通用户安装指南（Windows 10/11 x64 离线安装包 · v1.3）

普通用户无需安装 Python 或配置虚拟环境，直接从 GitHub Releases 下载离线安装程序 `PII-Redactor-Setup-<version>-x64.exe` 与校验文件 `SHA256SUMS.txt`：

1. **校验安装包完整性（推荐）**：
   ```powershell
   Get-FileHash .\PII-Redactor-Setup-1.3.0-x64.exe -Algorithm SHA256
   ```
   比对输出哈希与 `SHA256SUMS.txt` 一致后运行（正式版由 GitHub Actions 公开构建并附带 Build Provenance 溯源证明）。
2. **Windows SmartScreen 提示说明**：
   本开源发行版暂未附带商业代码签名证书，首次双击可能触发“Windows 已保护你的电脑”拦截提示；核对 `SHA256SUMS.txt` 无误后点击 **「更多信息」→「仍要运行」** 即可。
3. **双模式安装与目录解耦**：
   - 支持 **仅为当前用户安装（无需管理员权限，装至 `%LOCALAPPDATA%\Programs\PII Redactor\`）** 与 **为所有用户安装（需 UAC，装至 `C:\Program Files\PII Redactor\`）**；若本机已安装另一模式，安装向导会自动拦截并提示先卸载旧模式。
   - 只读程序与模型位于安装目录；设置、日志与 DPAPI 加密词库固定存放于 `%LOCALAPPDATA%\pii-redactor\`；脱敏输出默认落盘至 `%LOCALAPPDATA%\pii-redactor\output\`，可在软件 **「设置 → 常规设置 → 脱敏输出目录」** 随时改为任意可写文件夹（自动防自拖，拖入父目录时自动跳过输出目录）。
4. **资源管理器右键菜单与 Windows 11 提示**：
   - 勾选右键菜单后，支持对单个/多选文件或**整个文件夹**右键选择 **「使用 PII Redactor 脱敏」**（多选并发启动自动汇流至单一工作台实例，不弹多窗）。
   - **Windows 11 提示**：经典右键菜单位于右键后的 **「显示更多选项」**（或直接按 **`Shift + 右键`**）；若单次超过 Windows 经典的 15 个文件右键上限，请直接右键其所在**文件夹**或拖入工作台/悬浮岛。
5. **卸载默认保留数据**：
   - 卸载程序前会通过 Windows Restart Manager 平稳关闭托盘常驻进程，不卡文件占用。
   - 卸载默认保留全部配置、加密词库（`vault.dpapi`）与历史脱敏文件；即使在卸载末尾弹窗主动点击「是」清除设置与词库，也仅按白名单删除内部状态文件，**`output/` 脱敏输出目录与 `inbox/` 始终保留**。

## 开发者源码安装与本地复现构建

### 1. 标准虚拟环境安装（联网首次配置）

```powershell
cd <项目根目录>
python -m venv .venv
.venv\Scripts\python.exe -m pip install --upgrade pip setuptools wheel
.venv\Scripts\python.exe -m pip install --no-build-isolation -e ".[dev]"
```

### 2. 纯离线两步安装（基于本地 `wheels/` 目录）

```powershell
# 步骤 1：预装构建工具
.venv\Scripts\python.exe -m pip install --no-index --find-links wheels setuptools wheel
# 步骤 2：无构建隔离离线安装
.venv\Scripts\python.exe -m pip install --no-index --find-links wheels --no-build-isolation -e ".[dev]"
```

### 3. 离线模型完整性与运行库自检

本仓库 `models/manifest.json` 固化了 5 个本地离线模型（`ch_PP-OCRv4_det_infer.onnx`、`ch_PP-OCRv4_rec_infer.onnx`、`ch_ppocr_mobile_v2.0_cls_infer.onnx`、`ppocr_keys_v1.txt`、`face_detection_yunet_2023mar.onnx`）的 SHA-256 校验值（权重文件不入 Git）。执行以下命令完成 VC++ 原生扩展导入、SHA-256 核对与 ONNX Dry-Load 自检：

```powershell
.venv\Scripts\python.exe -m pii_redactor --check-models
```

退出码为 `0` 表示本机已处于 100% 离线就绪状态。

## 日常使用方式

### 1. 维护私有词表（工作区外 Windows DPAPI 加密存储，无明文 `.txt`）

为避免项目目录内的明文 `.txt` 被 AI Agent、IDE 索引或全局搜索扫到，私有敏感词表与白名单默认加密存储于工作区外的 `%LOCALAPPDATA%\pii-redactor\vault.dpapi`（采用 Windows 原生 `CryptProtectData` DPAPI 绑定当前 Windows 账户，零外部依赖、落盘零明文）。

- **推荐方式**：双击桌面 **PII脱敏-管理私有词库.lnk**（或在本地终端运行 `.venv\Scripts\python.exe -m pii_redactor words`），脱离 AI 对话框交互录入/删除词条；
- **零明文计数查看**：`.venv\Scripts\python.exe -m pii_redactor words count`。

### 2. 收件箱单次批处理（Sweep-and-Exit）

- 将常规文档/照片放入 `inbox/`；
- 将手机聊天截图放入 `inbox/chat/`（显式触发顶栏、头像列、群昵称带与 `@昵称` 盲涂）；
- 执行单次批处理：

```powershell
.venv\Scripts\python.exe -m pii_redactor sweep
```

产物路由规则：
- `output/`：正常通过自动脱敏的安全副本（命名为 `<清洗已知敏感词/号码后的原文件名>_TM.<后缀>`，原名无敏感词则原样保留 + `_TM`，重名自动追加 `_01`/`_02`）；
- `output/_review_needed/`：命中 4 类文档级高风险信号（`DOC_ZERO_CONTENT`、`HEADER_OR_PAGE_LOW_OCR_CONF`、`ANCHOR_WITHOUT_REDACTION`、`CHAT_UI_SUSPECTED_UNROUTED`）的软分流件，建议人工核对或用 `Stirling-PDF v3.5.0` 补涂；
- `archive/`：`inbox/` 原件无损留存（与输出件共享同一 `run_tag`）；
- `failed/`：加密 PDF、损坏图片、动画图或超 64 MP 图像的 Fail-Closed 隔离区。

### 3. 桌面工作台与自适应悬浮岛（v1.3 · Clear Liquid Glass Qt Quick 统一入口）

- **安装版用户**：直接双击桌面或开始菜单中的 **PII Redactor**（`pii-redactor.exe`），或在资源管理器中右键文件/文件夹选择 **「使用 PII Redactor 脱敏」**；
- **源码开发态**：可在桌面创建统一快捷方式 **`PII脱敏工具.lnk`**（目标：`<项目根目录>\.venv\Scripts\pythonw.exe <项目根目录>\scripts\pii_drop.py`，起始位置：`<项目根目录>`，图标：`assets/pii-redactor.ico`，任务栏通过独立 Win32 `AppUserModelID` 同步显示图标 `C · 黑匣隐私快门`）：
  - **直接双击图标**：打开暖矿石浅色紧凑桌面工作台（单实例唤醒、原生标题栏、极简顶栏仅留 `⚙ 设置` 与 `悬浮岛`，关闭按钮默认最小化至系统托盘）：
    - **通栏统一投递卡**：上半主区支持拖入/点击选文件或文件夹，下半并排 **「剪贴板脱敏 (`Ctrl+Shift+V`)」** 与 **「截屏即脱敏 (`Alt+Shift+A`)」** 双胶囊；全局热键 `Alt+Shift+A` 触发原生多屏框选截屏，主窗与悬浮岛自动隐身避让，原图全程内存流转零落盘、不进剪贴板历史；
    - **4 图标超紧凑边缘悬浮岛**：点击右上角 **「悬浮岛」** 收起为贴靠屏幕右/左/顶边缘的 `38×156 px`（顶边 `166×38 px`）暖矿石胶囊，空闲 15 秒自动缩为 `9×64 px` 极细贴边条；悬停顶部主图标自动展开主窗，4 图标覆盖 `主图标进度环` · `✂ 截屏即脱敏` · `清空清单` · `智能双态按钮`（空闲单击脱敏剪贴板，完成后变翠绿单击即 `Ctrl+C` 复制已脱敏文件或按住一键打包拖入 Agent）；
    - **强化队列与一栏直出**：4 核并行进度条与单调递减 ETA 倒计时、大批量 `≥4` 自动折叠投递区、`全部/已脱敏/需复核/异常` 4 档筛选与角标、异常/复核行一键 **「原文件」** 资源管理器定位、鼠标悬停缩略图高清放大预览；队列底栏常驻左 **「打开输出文件夹」** + 右二合一主按钮 **「复制 / 拖出」**；
    - **弹性内存释放**：突发进程 `C2–C4` 空闲 30 秒回收，主暖进程 `C1` 空闲 3 分钟自动回收（也可右键悬浮岛或托盘立即释放后台引擎）；
    - **设置与密码锁加密词库**：点击右上角 **`⚙ 设置`** 管理识别模式、停靠边、开机自启、自定义脱敏输出目录，以及位于 `%LOCALAPPDATA%\pii-redactor\vault.dpapi` 的加密词库（默认掩码防窥、可选 `scrypt` 离线密码锁、保留词内空格批量录入、勾选删除，变更对下一任务即时生效）；
  - **直接拖拽文件或文件夹到桌面图标**：自动唤醒已运行工作台（或无黑框启动新窗口）并入队处理；
  - **无头 CLI 回退**：传入 `--headless` 参数即可回退至原有命令行 `drop` 流程（如 `.venv\Scripts\python.exe scripts\pii_drop.py --headless <路径>`）。

> **Windows `Win+V` 剪贴板历史提示**：虽然本工具写回脱敏图时已附加 `CanIncludeInHistory=0` 与 `CanUploadToCloudClipboard=0` 阻止脱敏图入库与云同步，但系统截图瞬间 OS 可能已将未脱敏原图写入 `Win+V` 历史库。高敏感场景建议在 Windows 系统设置中关闭「剪贴板历史记录」或处理完成后手动清空。

## 验证与测试

```powershell
# 离线模型与 GUI 运行时自检
.venv\Scripts\python.exe -m pii_redactor --check-models

# 静态检查（含 packaging 薄入口）与类型检查
.venv\Scripts\ruff.exe check src tests scripts packaging
.venv\Scripts\mypy.exe src/pii_redactor

# 全量单元测试（含多进程、路径与设置、无头 GUI）
.venv\Scripts\pytest.exe tests/ -m "not e2e" -v

# 断网端到端验收套件（AC-1 ~ AC-6）
.venv\Scripts\pytest.exe tests/test_e2e_acceptance.py -v -s --run-e2e

# 本地复现构建 Windows x64 离线安装包（需安装 pyinstaller 与 Inno Setup 6）
pwsh -NoProfile -ExecutionPolicy Bypass -File packaging/build_installer.ps1
```

> 本地仅调试冻结产物（跳过 Inno Setup 封装）可传 `-SkipInno`；正式 Release 推送 `v*` 标签由 `.github/workflows/release-windows.yml` 自动完成构建、双冒烟测试、溯源证明与发布。

## 开源协议

本项目基于 **GNU Affero General Public License v3.0（AGPL-3.0-only）** 开源发布，完整协议见 [LICENSE](LICENSE)，第三方运行库、离线模型与 VC++ CRT 再分发声明见 [THIRD_PARTY_LICENSES.txt](THIRD_PARTY_LICENSES.txt)。

## 目录规划

- `src/pii_redactor/`：核心脱敏引擎（`core/` 含双池并发、Worker 与 DPAPI 加密词库）、流式适配器（`adapters/`）、五类检测器（`detectors/`）、PySide6 桌面工作台与悬浮岛/截屏（`gui/`）、三层路径与持久化设置（`paths.py`、`user_settings.py`）、路由状态机（`router.py`）与 CLI 主入口（`cli.py`）
- `packaging/`：PyInstaller `onedir + MERGE` 双入口（`entry_gui.py`、`entry_cli.py`、`pii_redactor.spec`）、精确锁文件（`requirements-lock.txt`）、Inno Setup 6 安装脚本（`installer.iss`）与统一构建脚本（`build_installer.ps1`）
- `.github/workflows/`：GitHub Actions Windows x64 离线安装包自动构建、冒烟验证与溯源发布流水线（`release-windows.yml`）
- `assets/`：正式多分辨率应用图标（`pii-redactor.ico`、`app_icon_c.png`）
- `scripts/`：开发态 Windows 桌面拖拽统一启动脚本（`pii_drop.py`）
- `tests/`：全量单元测试、合成语料工厂（`corpus_factory.py`）与 `AC-1` ~ `AC-6` 断网端到端验收套件
- `config/`：词表示例模板（私有敏感词与白名单主存储位于工作区外 `%LOCALAPPDATA%\pii-redactor\vault.dpapi`；可选兼容的本地 `custom_words.txt` / `allowlist.txt` 不入库）
- `models/`：离线模型清单 `manifest.json` 与本地固化的 `.onnx` / `ppocr_keys_v1.txt`（权重不入库）
- `inbox/`、`output/`、`archive/`、`failed/`、`logs/`、`samples/`：本地私有运行时目录（全部由 `.gitignore` 排除，严禁入库）
