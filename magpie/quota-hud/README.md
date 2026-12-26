# Magpie Quota HUD

一个零第三方依赖的 Windows WPF 悬浮窗 + 系统托盘图标，用于展示本地 Magpie 网关的额度余量、今日费用、缓存命中率与 Top 模型用量。图标可直接复用本目录的 `quota-hud.ico`（纯 3 柱图形，无文字或隐私信息）。

## 目录内容

| 文件 | 说明 |
| --- | --- |
| `quota-hud.ps1` | 主脚本（Windows PowerShell 5.1 + WPF）；读取同目录 `quota-hud.config.json`，不存在时使用内置通用默认配置 |
| `start-quota-hud.vbs` | 无窗口启动器：由 `WScript.Shell` 以隐藏窗口方式拉起同目录 `quota-hud.ps1` |
| `quota-hud.ico` | 托盘与窗口图标（16×16 / 32×32） |
| `quota-hud.config.example.json` | 配置模板；复制为 `quota-hud.config.json` 后按需修改（已被 `.gitignore` 忽略） |

## 环境要求

- Windows 10/11，自带 Windows PowerShell 5.1（无需安装额外模块）。
- 本机 Magpie 网关已在回环地址运行（默认 `http://127.0.0.1:3425`）。
- 脚本只允许访问本机回环地址（`127.0.0.1` / `localhost` / `::1`）；`baseUrl` 若配置为其它主机会自动回退到 `http://127.0.0.1:3425`。

## 安装与启动

1. 将整个 `quota-hud` 目录复制到一个固定位置，例如：

   ```powershell
   $dest = Join-Path $env:USERPROFILE '.config\magpie\quota-hud'
   New-Item -ItemType Directory -Force -Path $dest | Out-Null
   Copy-Item -Recurse -Force .\quota-hud\* $dest
   ```

2. 可选：复制配置模板并按自己的供应商 ID 修改：

   ```powershell
   Copy-Item (Join-Path $dest 'quota-hud.config.example.json') (Join-Path $dest 'quota-hud.config.json')
   ```

3. 手动启动：

   ```powershell
   powershell.exe -STA -NoProfile -ExecutionPolicy Bypass -File (Join-Path $dest 'quota-hud.ps1')
   ```

   或双击 `start-quota-hud.vbs` 以无窗口方式启动。

状态文件 `quota-hud-state.json` 与日志 `quota-hud.log` 默认写入 `%USERPROFILE%\.config\magpie\`；脚本不会把实名路径写死在代码里。

## 配置文件说明

`quota-hud.ps1` 启动时读取**同目录**的 `quota-hud.config.json`（UTF-8 JSON）。文件不存在或解析失败时使用以下通用的内置默认值：

```json
{
  "baseUrl": "http://127.0.0.1:3425",
  "pollIntervalSeconds": 15,
  "quotaProvider": "provider-primary",
  "title": "Magpie Quota HUD",
  "quotaSectionTitle": "Quota · Primary Plan",
  "baseQuotaLabel": "Monthly base",
  "boosterQuotaLabel": "Booster pack",
  "usageSectionTitle": "Today's Usage",
  "accounts": [
    { "provider": "provider-secondary", "label": "provider-secondary" },
    { "provider": "provider-primary", "label": "provider-primary" }
  ],
  "providerAliases": {
    "provider-secondary": "proj",
    "provider-primary": "plan"
  },
  "openMagpieCommand": "%LOCALAPPDATA%\\Programs\\magpie\\magpie.com"
}
```

| 字段 | 说明 |
| --- | --- |
| `baseUrl` | 本机 Magpie 网关地址；仅允许回环地址，默认 `http://127.0.0.1:3425` |
| `pollIntervalSeconds` | 轮询间隔秒数（限制在 3～3600 秒） |
| `quotaProvider` | 额度卡片中优先匹配的供应商 ID；找不到时回退到第一张卡片 |
| `title` | 悬浮窗标题 |
| `quotaSectionTitle` / `baseQuotaLabel` / `boosterQuotaLabel` / `usageSectionTitle` | 悬浮窗展示文案 |
| `accounts` | 今日用量面板的两个展示槽位（最多读取前两项）：`provider` 与 `label` 对应 `/v1/magpie/usage` 返回的 `accounts[].provider` |
| `providerAliases` | 模型列表中供应商前缀的缩写映射；未配置时原样显示 |
| `openMagpieCommand` | 托盘菜单「打开 Magpie 主窗口」执行的程序路径，支持 `%VAR%` 环境变量 |

所有字段都可省略；缺失字段回退到通用默认值。

## 开机自启

### 方式一：Startup 目录放快捷方式（推荐）

1. 按 `Win + R`，输入 `shell:startup` 回车，打开当前用户的启动文件夹。
2. 在启动文件夹中新建指向 `start-quota-hud.vbs` 的快捷方式（右键 → 新建 → 快捷方式，目标填 `wscript.exe "<你的目录>\start-quota-hud.vbs"`）。

### 方式二：任务计划程序

创建登录时触发的任务，操作为 `wscript.exe "<你的目录>\start-quota-hud.vbs"`，勾选「仅在用户登录时运行」。脚本自带单实例互斥锁（`Local\MagpieQuotaHud_v2`），重复启动会直接退出，不会出现多个悬浮窗。

## 使用说明

- 左键拖动卡片移动位置；双击卡片或点击右上角按钮展开 / 收起详情面板。
- 右上角 `×` 隐藏到托盘；左键单击托盘图标重新显示。
- 托盘右键菜单支持显示/隐藏、置前显示、重置位置、立即刷新、保持置顶、透明度与退出。
- 卡片右键菜单同样支持刷新、展开/收起、隐藏、透明度、打开 Magpie 主窗口与退出。
- 状态（位置、展开状态、透明度、置顶）保存到 `%USERPROFILE%\.config\magpie\quota-hud-state.json`。

## 排查

| 现象 | 排查步骤 |
| --- | --- |
| 顶部显示「Magpie 未连接」 | 确认 Magpie 网关已启动并监听 `127.0.0.1:3425`；在 PowerShell 中执行 `Invoke-RestMethod http://127.0.0.1:3425/v1/magpie/quotas` 验证；若是 WSL 中运行 Magpie 而 Windows 访问不到，请确认端口转发或网关监听地址 |
| 配置不生效 | 确认 `quota-hud.config.json` 与 `quota-hud.ps1` 在**同一目录**且为 UTF-8；查看 `%USERPROFILE%\.config\magpie\quota-hud.log` 中的 `config load error` 记录 |
| 提示无法执行脚本 | 使用 `powershell.exe -ExecutionPolicy Bypass -File ...` 或 `start-quota-hud.vbs` 启动，不要直接修改系统级执行策略 |
| 窗口不见或位置异常 | 右键托盘图标选择「重置位置到右上角」或「置前显示」；也可删除 `quota-hud-state.json` 后重启 |
| 托盘没有图标 | 完全退出旧实例后重新运行；检查 `quota-hud.ico` 是否与脚本同目录 |
| 字体/布局异常 | 系统需具备 Segoe UI 与微软雅黑 UI 字体；高 DPI 下可在 Windows 显示设置中调整缩放 |

## 安全说明

- 脚本仅访问 `/v1/magpie/quotas` 与 `/v1/magpie/usage?period=today` 两个只读接口，不发送任何凭据。
- 不在仓库内保存个人路径、真实供应商账号或密钥；示例配置只使用通用占位符。
