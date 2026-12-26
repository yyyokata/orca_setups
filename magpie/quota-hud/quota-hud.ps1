# Magpie Quota & Usage Floating HUD + System Tray Icon (Windows WPF, zero dependencies)
# Configuration: reads quota-hud.config.json next to this script when present;
# otherwise falls back to generic built-in defaults. Only loopback URLs are allowed.
Add-Type -AssemblyName PresentationFramework
Add-Type -AssemblyName PresentationCore
Add-Type -AssemblyName WindowsBase
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

Add-Type @"
using System;
using System.Runtime.InteropServices;
public static class HudWin32 {
    public static readonly IntPtr HWND_TOPMOST = new IntPtr(-1);
    public const int GWL_EXSTYLE = -20;
    public const int WS_EX_TOOLWINDOW = 0x00000080;
    public const uint SWP_NOSIZE = 0x0001;
    public const uint SWP_NOMOVE = 0x0002;
    public const uint SWP_NOACTIVATE = 0x0010;
    public const uint SWP_SHOWWINDOW = 0x0040;

    [DllImport("user32.dll")]
    public static extern int GetWindowLong(IntPtr hWnd, int nIndex);

    [DllImport("user32.dll")]
    public static extern int SetWindowLong(IntPtr hWnd, int nIndex, int dwNewLong);

    [DllImport("user32.dll")]
    [return: MarshalAs(UnmanagedType.Bool)]
    public static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);
}
"@

# Single-instance guard
$createdNew = $false
$mutex = New-Object System.Threading.Mutex($true, "Local\MagpieQuotaHud_v2", [ref]$createdNew)
if (-not $createdNew) {
    exit 0
}

$script:ScriptDir   = $PSScriptRoot
$script:ConfigDir   = Join-Path $env:USERPROFILE ".config\magpie"
$script:ConfigPath  = Join-Path $script:ScriptDir "quota-hud.config.json"
$script:StatePath   = Join-Path $script:ConfigDir "quota-hud-state.json"
$script:LogPath     = Join-Path $script:ConfigDir "quota-hud.log"
$script:IconPath    = Join-Path $script:ScriptDir "quota-hud.ico"
$script:Expanded    = $true
$script:CardAlpha   = 0.90
$script:ReallyExit  = $false
$script:HudShown    = $true
$script:Hwnd        = [IntPtr]::Zero
$script:RawConfig   = $null

function Write-HudLog($msg) {
    try {
        if (-not (Test-Path $script:ConfigDir)) {
            New-Item -ItemType Directory -Path $script:ConfigDir -Force | Out-Null
        }
        $line = "[{0}] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
        Add-Content -Path $script:LogPath -Value $line -Encoding UTF8
    } catch {}
}

function Get-ConfigProp($obj, $name, $default) {
    if ($null -ne $obj -and ($obj.PSObject.Properties.Name -contains $name)) {
        $value = $obj.$name
        if ($null -ne $value) { return $value }
    }
    return $default
}

function Get-LoopbackBaseUrl($value) {
    try {
        $uri = [Uri]$value
        if ($uri.Scheme -ne "http" -and $uri.Scheme -ne "https") { throw "unsupported scheme" }
        if ($uri.Host -notin @("127.0.0.1", "localhost", "::1")) { throw "non-loopback host" }
        if ($uri.UserInfo -or $uri.Query -or $uri.Fragment) { throw "unexpected uri parts" }
        return $uri.GetLeftPart([UriPartial]::Authority)
    } catch {
        return "http://127.0.0.1:3425"
    }
}

if (Test-Path $script:ConfigPath) {
    try {
        $script:RawConfig = Get-Content -Path $script:ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
    } catch {
        Write-HudLog ("config load error: " + $_.Exception.Message)
    }
}

$script:BaseUrl = Get-LoopbackBaseUrl (Get-ConfigProp $script:RawConfig "baseUrl" "http://127.0.0.1:3425")
$script:PollSeconds = [int](Get-ConfigProp $script:RawConfig "pollIntervalSeconds" 15)
if ($script:PollSeconds -lt 3) { $script:PollSeconds = 3 }
if ($script:PollSeconds -gt 3600) { $script:PollSeconds = 3600 }
$script:QuotaProvider = [string](Get-ConfigProp $script:RawConfig "quotaProvider" "provider-primary")
$script:Title = [string](Get-ConfigProp $script:RawConfig "title" "Magpie Quota HUD")
$script:QuotaSectionTitle = [string](Get-ConfigProp $script:RawConfig "quotaSectionTitle" "Quota")
$script:BaseQuotaLabel = [string](Get-ConfigProp $script:RawConfig "baseQuotaLabel" "Base quota")
$script:BoosterQuotaLabel = [string](Get-ConfigProp $script:RawConfig "boosterQuotaLabel" "Booster pack")
$script:UsageSectionTitle = [string](Get-ConfigProp $script:RawConfig "usageSectionTitle" "Today's Usage")
$script:OpenMagpieCommand = [string](Get-ConfigProp $script:RawConfig "openMagpieCommand" (Join-Path $env:LOCALAPPDATA "Programs\magpie\magpie.com"))

$script:Accounts = @()
$cfgAccounts = Get-ConfigProp $script:RawConfig "accounts" $null
if ($null -ne $cfgAccounts) {
    foreach ($entry in $cfgAccounts) {
        $script:Accounts += @{
            provider = [string](Get-ConfigProp $entry "provider" "")
            label    = [string](Get-ConfigProp $entry "label" "")
        }
    }
}
if ($script:Accounts.Count -lt 2) {
    $script:Accounts = @(
        @{ provider = "provider-secondary"; label = "provider-secondary" },
        @{ provider = "provider-primary"; label = "provider-primary" }
    )
}

$script:ProviderAliases = @{}
$cfgAliases = Get-ConfigProp $script:RawConfig "providerAliases" $null
if ($null -ne $cfgAliases) {
    foreach ($prop in $cfgAliases.PSObject.Properties) {
        $script:ProviderAliases[$prop.Name] = [string]$prop.Value
    }
}
if ($script:ProviderAliases.Count -eq 0) {
    $script:ProviderAliases["provider-secondary"] = "proj"
    $script:ProviderAliases["provider-primary"] = "plan"
}

if (-not (Test-Path $script:IconPath)) {
    $script:IconPath = Join-Path $script:ConfigDir "quota-hud.ico"
}

function Load-HudState {
    if (Test-Path $script:StatePath) {
        try {
            return (Get-Content -Path $script:StatePath -Raw -Encoding UTF8 | ConvertFrom-Json)
        } catch {}
    }
    return $null
}

function Save-HudState($win) {
    try {
        $obj = @{
            left     = [Math]::Round($win.Left)
            top      = [Math]::Round($win.Top)
            expanded = $script:Expanded
            alpha    = $script:CardAlpha
            topmost  = $win.Topmost
        }
        if (-not (Test-Path $script:ConfigDir)) { New-Item -ItemType Directory -Path $script:ConfigDir -Force | Out-Null }
        $obj | ConvertTo-Json | Set-Content -Path $script:StatePath -Encoding UTF8
    } catch {}
}

function Fetch-Json($path) {
    if (-not $path.StartsWith("/v1/magpie/")) { throw "unsupported endpoint path" }
    $req = [System.Net.HttpWebRequest]::Create($script:BaseUrl + $path)
    $req.Timeout = 3000
    $req.ReadWriteTimeout = 3000
    $req.Method = "GET"
    $resp = $req.GetResponse()
    try {
        $sr = New-Object System.IO.StreamReader($resp.GetResponseStream(), [System.Text.Encoding]::UTF8)
        $text = $sr.ReadToEnd()
        $sr.Close()
        return ($text | ConvertFrom-Json)
    } finally {
        $resp.Close()
    }
}

function Format-Usd($val) {
    if ($null -eq $val) { return "$0" }
    $v = [double]$val
    if ($v -ge 100) { return ("$" + [Math]::Round($v, 1).ToString("0.#")) }
    if ($v -ge 10)  { return ("$" + $v.ToString("0.0")) }
    return ("$" + $v.ToString("0.00"))
}

function Format-Reset($iso) {
    if (-not $iso) { return "" }
    try {
        $dt = [DateTimeOffset]::Parse($iso)
        $span = $dt - [DateTimeOffset]::Now
        if ($span.TotalSeconds -le 0) { return "即将重置" }
        if ($span.TotalDays -ge 1) {
            return ("↻ " + [int][Math]::Floor($span.TotalDays) + "d" + $span.Hours + "h")
        }
        return ("↻ " + [int][Math]::Floor($span.TotalHours) + "h" + $span.Minutes + "m")
    } catch { return "" }
}

function Short-Model($id) {
    if (-not $id) { return "-" }
    $parts = $id -split "/", 2
    $p = if ($parts.Length -eq 2) { $parts[0] } else { "" }
    $m = if ($parts.Length -eq 2) { $parts[1] } else { $parts[0] }
    $tag = if ($p -and $script:ProviderAliases.ContainsKey($p)) { $script:ProviderAliases[$p] } else { $p }
    if ($m.Length -gt 22) { $m = $m.Substring(0, 21) + "…" }
    if ($tag) { return "$tag/$m" }
    return $m
}

function Get-HudTrayIcon {
    if (Test-Path $script:IconPath) {
        try {
            return (New-Object System.Drawing.Icon($script:IconPath))
        } catch {}
    }
    $bmp = New-Object System.Drawing.Bitmap(16, 16)
    $g = [System.Drawing.Graphics]::FromImage($bmp)
    $g.Clear([System.Drawing.Color]::FromArgb(255, 18, 24, 38))
    $g.FillRectangle((New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(255, 52, 211, 153))), 3, 7, 2, 6)
    $g.FillRectangle((New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(255, 56, 189, 248))), 7, 4, 2, 9)
    $g.FillRectangle((New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(255, 251, 191, 36))), 11, 9, 2, 4)
    $g.Dispose()
    return [System.Drawing.Icon]::FromHandle($bmp.GetHicon())
}

function Set-TrayTip($tray, $text) {
    if (-not $tray) { return }
    if ($text.Length -gt 63) { $text = $text.Substring(0, 62) + "…" }
    try { $tray.Text = $text } catch {}
}

# WPF Application with explicit shutdown so Window.Hide() NEVER exits the app!
$app = [System.Windows.Application]::Current
if (-not $app) {
    $app = New-Object System.Windows.Application
}
$app.ShutdownMode = [System.Windows.ShutdownMode]::OnExplicitShutdown

[xml]$xaml = @"
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
        xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
        Title="Magpie Quota HUD"
        WindowStyle="None"
        AllowsTransparency="True"
        Background="Transparent"
        Topmost="True"
        ShowInTaskbar="False"
        ResizeMode="NoResize"
        SizeToContent="Height"
        Width="372"
        FontFamily="Segoe UI, Microsoft YaHei UI">
    <Border x:Name="CardBorder"
            CornerRadius="12"
            Background="#E6151820"
            BorderBrush="#38FFFFFF"
            BorderThickness="1"
            Padding="12,9,12,10"
            Margin="6">
        <Border.Effect>
            <DropShadowEffect BlurRadius="14" ShadowDepth="2" Opacity="0.45" Color="#000000"/>
        </Border.Effect>
        <StackPanel>
            <!-- Compact Top Bar -->
            <Grid>
                <Grid.ColumnDefinitions>
                    <ColumnDefinition Width="Auto"/>
                    <ColumnDefinition Width="*"/>
                    <ColumnDefinition Width="Auto"/>
                    <ColumnDefinition Width="Auto"/>
                </Grid.ColumnDefinitions>

                <StackPanel Grid.Column="0" Orientation="Horizontal" VerticalAlignment="Center">
                    <Ellipse x:Name="StatusDot" Width="8" Height="8" Fill="#22C55E" Margin="0,0,7,0" VerticalAlignment="Center"/>
                    <TextBlock Text="Magpie" Foreground="#F1F5F9" FontWeight="SemiBold" FontSize="12.5" VerticalAlignment="Center"/>
                </StackPanel>

                <StackPanel Grid.Column="1" Orientation="Horizontal" HorizontalAlignment="Right" VerticalAlignment="Center" Margin="8,0,6,0">
                    <TextBlock x:Name="TopQuotaText" Text="—" Foreground="#34D399" FontWeight="SemiBold" FontSize="12" Margin="0,0,9,0"/>
                    <TextBlock x:Name="TopCostText" Text="—" Foreground="#E2E8F0" FontSize="12" Margin="0,0,8,0"/>
                    <TextBlock x:Name="TopCacheText" Text="—" Foreground="#93C5FD" FontSize="11.5"/>
                </StackPanel>

                <Button x:Name="ToggleBtn" Grid.Column="2" Content="▴" Width="22" Height="20"
                        Background="Transparent" Foreground="#94A3B8" BorderThickness="0"
                        FontSize="11" Cursor="Hand" ToolTip="展开 / 收起面板"/>
                <Button x:Name="CloseBtn" Grid.Column="3" Content="×" Width="20" Height="20"
                        Background="Transparent" Foreground="#64748B" BorderThickness="0"
                        FontSize="13" Cursor="Hand" ToolTip="隐藏到右下角托盘（再点托盘图标恢复）"/>
            </Grid>

            <!-- Compact thin progress bar -->
            <Grid x:Name="CompactBarWrap" Height="3" Margin="0,6,0,0" Visibility="Collapsed">
                <Border CornerRadius="2" Background="#24FFFFFF"/>
                <Border x:Name="CompactBarFill" CornerRadius="2" Background="#22C55E" HorizontalAlignment="Left" Width="0"/>
            </Grid>

            <!-- Expanded Detail Panel -->
            <StackPanel x:Name="DetailPanel" Margin="0,8,0,0">
                <Border Height="1" Background="#1FFFFFFF" Margin="0,0,0,8"/>

                <!-- Quota Section -->
                <Grid Margin="0,0,0,4">
                    <TextBlock x:Name="QuotaSectionTitleText" Text="Quota" Foreground="#94A3B8" FontSize="11" FontWeight="SemiBold"/>
                    <TextBlock x:Name="ResetText" Text="" Foreground="#64748B" FontSize="10.5" HorizontalAlignment="Right"/>
                </Grid>

                <!-- Base Monthly Row -->
                <Grid Margin="0,2,0,2">
                    <TextBlock x:Name="BaseLabelText" Text="Base quota" Foreground="#CBD5E1" FontSize="11.5"/>
                    <TextBlock x:Name="BaseQuotaLabel" Text="—" Foreground="#E2E8F0" FontSize="11.5" HorizontalAlignment="Right"/>
                </Grid>
                <Grid Height="5" Margin="0,1,0,6">
                    <Border CornerRadius="3" Background="#22FFFFFF"/>
                    <Border x:Name="BaseBarFill" CornerRadius="3" Background="#F59E0B" HorizontalAlignment="Left" Width="0"/>
                </Grid>

                <!-- Booster Row -->
                <StackPanel x:Name="BoosterBlock">
                    <Grid Margin="0,0,0,2">
                        <TextBlock x:Name="BoosterLabelText" Text="Booster pack" Foreground="#CBD5E1" FontSize="11.5"/>
                        <TextBlock x:Name="BoosterQuotaLabel" Text="—" Foreground="#34D399" FontSize="11.5" FontWeight="SemiBold" HorizontalAlignment="Right"/>
                    </Grid>
                    <Grid Height="5" Margin="0,1,0,6">
                        <Border CornerRadius="3" Background="#22FFFFFF"/>
                        <Border x:Name="BoosterBarFill" CornerRadius="3" Background="#22C55E" HorizontalAlignment="Left" Width="0"/>
                    </Grid>
                </StackPanel>

                <Border Height="1" Background="#1FFFFFFF" Margin="0,3,0,8"/>

                <!-- Usage Section -->
                <Grid Margin="0,0,0,4">
                    <TextBlock x:Name="UsageSectionTitleText" Text="Today's Usage" Foreground="#94A3B8" FontSize="11" FontWeight="SemiBold"/>
                    <TextBlock x:Name="UsageSummaryRight" Text="—" Foreground="#93C5FD" FontSize="11" HorizontalAlignment="Right"/>
                </Grid>

                <Grid Margin="0,1,0,6">
                    <Grid.ColumnDefinitions>
                        <ColumnDefinition Width="*"/>
                        <ColumnDefinition Width="*"/>
                    </Grid.ColumnDefinitions>
                    <Border Grid.Column="0" Background="#14FFFFFF" CornerRadius="6" Padding="7,4" Margin="0,0,4,0">
                        <StackPanel>
                            <TextBlock x:Name="AcctPrimaryLabel" Text="provider-secondary" Foreground="#94A3B8" FontSize="10"/>
                            <TextBlock x:Name="AcctPrimaryText" Text="—" Foreground="#F8FAFC" FontSize="11.5" FontWeight="SemiBold"/>
                        </StackPanel>
                    </Border>
                    <Border Grid.Column="1" Background="#14FFFFFF" CornerRadius="6" Padding="7,4" Margin="4,0,0,0">
                        <StackPanel>
                            <TextBlock x:Name="AcctSecondaryLabel" Text="provider-primary" Foreground="#94A3B8" FontSize="10"/>
                            <TextBlock x:Name="AcctSecondaryText" Text="—" Foreground="#F8FAFC" FontSize="11.5" FontWeight="SemiBold"/>
                        </StackPanel>
                    </Border>
                </Grid>

                <!-- Top Models -->
                <StackPanel x:Name="ModelsPanel" Margin="0,0,0,4"/>

                <!-- Footer -->
                <Grid Margin="0,4,0,0">
                    <TextBlock x:Name="FooterText" Text="刷新中…" Foreground="#64748B" FontSize="10"/>
                    <TextBlock Text="左键拖动 · 托盘图标控制" Foreground="#475569" FontSize="10" HorizontalAlignment="Right"/>
                </Grid>
            </StackPanel>
        </StackPanel>
    </Border>
</Window>
"@

$reader = New-Object System.Xml.XmlNodeReader $xaml
$window = [Windows.Markup.XamlReader]::Load($reader)
$window.Title = $script:Title

$CardBorder        = $window.FindName("CardBorder")
$StatusDot         = $window.FindName("StatusDot")
$TopQuotaText      = $window.FindName("TopQuotaText")
$TopCostText       = $window.FindName("TopCostText")
$TopCacheText      = $window.FindName("TopCacheText")
$ToggleBtn         = $window.FindName("ToggleBtn")
$CloseBtn          = $window.FindName("CloseBtn")
$CompactBarWrap    = $window.FindName("CompactBarWrap")
$CompactBarFill    = $window.FindName("CompactBarFill")
$DetailPanel       = $window.FindName("DetailPanel")
$QuotaSectionTitleText = $window.FindName("QuotaSectionTitleText")
$ResetText         = $window.FindName("ResetText")
$BaseLabelText     = $window.FindName("BaseLabelText")
$BaseQuotaLabel    = $window.FindName("BaseQuotaLabel")
$BaseBarFill       = $window.FindName("BaseBarFill")
$BoosterBlock      = $window.FindName("BoosterBlock")
$BoosterLabelText  = $window.FindName("BoosterLabelText")
$BoosterQuotaLabel = $window.FindName("BoosterQuotaLabel")
$BoosterBarFill    = $window.FindName("BoosterBarFill")
$UsageSectionTitleText = $window.FindName("UsageSectionTitleText")
$UsageSummaryRight = $window.FindName("UsageSummaryRight")
$AcctPrimaryLabel  = $window.FindName("AcctPrimaryLabel")
$AcctPrimaryText   = $window.FindName("AcctPrimaryText")
$AcctSecondaryLabel = $window.FindName("AcctSecondaryLabel")
$AcctSecondaryText = $window.FindName("AcctSecondaryText")
$ModelsPanel       = $window.FindName("ModelsPanel")
$FooterText        = $window.FindName("FooterText")

$QuotaSectionTitleText.Text = $script:QuotaSectionTitle
$BaseLabelText.Text = $script:BaseQuotaLabel
$BoosterLabelText.Text = $script:BoosterQuotaLabel
$UsageSectionTitleText.Text = $script:UsageSectionTitle
$AcctPrimaryLabel.Text = $script:Accounts[0].label
$AcctSecondaryLabel.Text = $script:Accounts[1].label

function Brush-FromHex($hex) {
    return (New-Object System.Windows.Media.BrushConverter).ConvertFromString($hex)
}

function Apply-Alpha($alpha) {
    $script:CardAlpha = $alpha
    $a = [byte][Math]::Round($alpha * 255)
    $CardBorder.Background = New-Object System.Windows.Media.SolidColorBrush([System.Windows.Media.Color]::FromArgb($a, 21, 24, 32))
}

function Apply-ExpandState {
    if ($script:Expanded) {
        $DetailPanel.Visibility    = "Visible"
        $CompactBarWrap.Visibility = "Collapsed"
        $ToggleBtn.Content         = "▴"
    } else {
        $DetailPanel.Visibility    = "Collapsed"
        $CompactBarWrap.Visibility = "Visible"
        $ToggleBtn.Content         = "▾"
    }
}

function Reset-HudPosition {
    $wa = [System.Windows.SystemParameters]::WorkArea
    $window.Left = $wa.Right - $window.Width - 18
    $window.Top  = $wa.Top + 16
    Save-HudState $window
}

function Ensure-OnScreen {
    $wa = [System.Windows.SystemParameters]::WorkArea
    if ($window.Left -lt $wa.Left -or $window.Left -gt ($wa.Right - 80) -or $window.Top -lt $wa.Top -or $window.Top -gt ($wa.Bottom - 40)) {
        Reset-HudPosition
    }
}

function Reassert-Topmost {
    if ($window.Topmost -and $window.IsVisible -and $script:Hwnd -ne [IntPtr]::Zero) {
        try {
            [HudWin32]::SetWindowPos($script:Hwnd, [HudWin32]::HWND_TOPMOST, 0, 0, 0, 0, ([HudWin32]::SWP_NOMOVE -bor [HudWin32]::SWP_NOSIZE -bor [HudWin32]::SWP_NOACTIVATE)) | Out-Null
        } catch {}
    }
}

function Show-Hud {
    Ensure-OnScreen
    $script:HudShown = $true
    $window.WindowState = "Normal"
    $window.Visibility = "Visible"
    $window.Show()
    if ($window.Topmost) {
        $window.Topmost = $false
        $window.Topmost = $true
        if ($script:Hwnd -ne [IntPtr]::Zero) {
            try {
                [HudWin32]::SetWindowPos($script:Hwnd, [HudWin32]::HWND_TOPMOST, 0, 0, 0, 0, ([HudWin32]::SWP_NOMOVE -bor [HudWin32]::SWP_NOSIZE -bor [HudWin32]::SWP_SHOWWINDOW)) | Out-Null
            } catch {}
        }
    }
    $window.Activate() | Out-Null
}

function Hide-Hud {
    $script:HudShown = $false
    $window.Hide()
}

function Toggle-Hud {
    if ($script:HudShown -and $window.IsVisible -and $window.WindowState -ne "Minimized") {
        Hide-Hud
    } else {
        Show-Hud
    }
}

function Exit-Hud {
    $script:ReallyExit = $true
    Save-HudState $window
    try { $timer.Stop() } catch {}
    try { $tray.Visible = $false; $tray.Dispose() } catch {}
    try { $window.Close() } catch {}
    try { $app.Shutdown() } catch {}
}

function Open-Magpie {
    $exe = [Environment]::ExpandEnvironmentVariables($script:OpenMagpieCommand)
    if (Test-Path $exe) { Start-Process -FilePath $exe -WindowStyle Hidden }
}

# Restore saved position & state
$saved = Load-HudState
if ($saved) {
    $window.Left = [double]$saved.left
    $window.Top  = [double]$saved.top
    Ensure-OnScreen
    if ($null -ne $saved.expanded) { $script:Expanded = [bool]$saved.expanded }
    if ($null -ne $saved.alpha)    { $script:CardAlpha = [double]$saved.alpha }
    if ($null -ne $saved.topmost)  { $window.Topmost = [bool]$saved.topmost }
} else {
    Reset-HudPosition
}
Apply-Alpha $script:CardAlpha
Apply-ExpandState

# Distinct custom System Tray Icon (3-bar colorful HUD badge, NOT Magpie's bird)
$tray = New-Object System.Windows.Forms.NotifyIcon
$tray.Icon = Get-HudTrayIcon
$tray.Text = "Magpie HUD"
$tray.Visible = $true

$trayMenu = New-Object System.Windows.Forms.ContextMenuStrip

$tmiShowHide = $trayMenu.Items.Add("显示 / 隐藏悬浮条")
$tmiShowHide.Add_Click({ Toggle-Hud })

$tmiBringFront = $trayMenu.Items.Add("置前显示（防被盖住）")
$tmiBringFront.Add_Click({ Show-Hud })

$tmiResetPos = $trayMenu.Items.Add("重置位置到右上角")
$tmiResetPos.Add_Click({ Reset-HudPosition; Show-Hud })

$tmiToggleExpand = $trayMenu.Items.Add("展开 / 收起面板")
$tmiToggleExpand.Add_Click({
    $script:Expanded = -not $script:Expanded
    Apply-ExpandState
    Save-HudState $window
    if (-not $window.IsVisible) { Show-Hud }
})

$tmiRefresh = $trayMenu.Items.Add("立即刷新")
$tmiRefresh.Add_Click({ Update-Data })

$tmiTop = New-Object System.Windows.Forms.ToolStripMenuItem("保持置顶")
$tmiTop.CheckOnClick = $true
$tmiTop.Checked = $window.Topmost
$tmiTop.Add_Click({
    $window.Topmost = $tmiTop.Checked
    $miTop.IsChecked = $tmiTop.Checked
    if ($window.Topmost) { Reassert-Topmost }
    Save-HudState $window
})
$trayMenu.Items.Add($tmiTop) | Out-Null

$trayMenu.Items.Add("-") | Out-Null

$tmiOpenMagpie = $trayMenu.Items.Add("打开 Magpie 主窗口")
$tmiOpenMagpie.Add_Click({ Open-Magpie })

$tmiExit = $trayMenu.Items.Add("退出悬浮条")
$tmiExit.Add_Click({ Exit-Hud })

$tray.ContextMenuStrip = $trayMenu

# Use MouseUp (not MouseClick) so rapid clicks within Windows 500ms double-click window are NEVER swallowed!
$tray.Add_MouseUp({
    param($s, $e)
    if ($e.Button -eq [System.Windows.Forms.MouseButtons]::Left) {
        Toggle-Hud
    }
})

function Update-Data {
    $barMaxWidth = 334.0
    try {
        $qResp = Fetch-Json "/v1/magpie/quotas"
        $uResp = Fetch-Json "/v1/magpie/usage?period=today"
        $StatusDot.Fill = Brush-FromHex "#22C55E"

        $trayQuota = ""
        $quotaCard = $null
        if ($qResp.data) {
            $quotaCard = $qResp.data | Where-Object { $_.provider -eq $script:QuotaProvider } | Select-Object -First 1
            if (-not $quotaCard) { $quotaCard = $qResp.data | Select-Object -First 1 }
        }

        if ($quotaCard -and $quotaCard.windows -and $quotaCard.windows.Count -gt 0) {
            $base = $quotaCard.windows[0]
            $baseLimit = if ($null -ne $base.limit) { [double]$base.limit } else { 0.0 }
            $baseUsedAmt = if ($null -ne $base.amount) { [double]$base.amount } else { ($baseLimit * ([double]$base.used) / 100.0) }
            $baseLeft = [Math]::Max(0.0, $baseLimit - $baseUsedAmt)
            $basePct = [Math]::Min(100.0, [Math]::Max(0.0, [double]$base.used))

            $ResetText.Text = Format-Reset $base.resetsAt
            $BaseQuotaLabel.Text = ("{0:0.#}%  ({1} / {2})" -f $basePct, (Format-Usd $baseUsedAmt), (Format-Usd $baseLimit))
            $BaseBarFill.Width = [Math]::Round($barMaxWidth * $basePct / 100.0)
            $BaseBarFill.Background = if ($basePct -ge 95) { Brush-FromHex "#EF4444" } elseif ($basePct -ge 80) { Brush-FromHex "#F59E0B" } else { Brush-FromHex "#3B82F6" }

            $activeRemainPct = 100.0 - $basePct
            if ($quotaCard.windows.Count -ge 2) {
                $BoosterBlock.Visibility = "Visible"
                $boost = $quotaCard.windows[1]
                $bLimit = if ($null -ne $boost.limit) { [double]$boost.limit } else { 0.0 }
                $bUsedPct = [Math]::Min(100.0, [Math]::Max(0.0, [double]$boost.used))
                $bUsedAmt = if ($null -ne $boost.amount) { [double]$boost.amount } else { ($bLimit * $bUsedPct / 100.0) }
                $bLeft = [Math]::Max(0.0, $bLimit - $bUsedAmt)
                $bRemPct = 100.0 - $bUsedPct

                $BoosterQuotaLabel.Text = ("剩 {0} / {1} ({2:0.#}%)" -f (Format-Usd $bLeft), (Format-Usd $bLimit), $bRemPct)
                $BoosterBarFill.Width = [Math]::Round($barMaxWidth * $bRemPct / 100.0)
                $boostColor = if ($bRemPct -le 15) { "#EF4444" } elseif ($bRemPct -le 40) { "#F59E0B" } else { "#22C55E" }
                $BoosterBarFill.Background = Brush-FromHex $boostColor
                $BoosterQuotaLabel.Foreground = Brush-FromHex $boostColor

                if ($baseLeft -gt 0.5) {
                    $trayQuota = "剩" + (Format-Usd ($baseLeft + $bLeft))
                    $TopQuotaText.Text = ("剩 " + (Format-Usd ($baseLeft + $bLeft)))
                    $activeRemainPct = ($baseLeft + $bLeft) / [Math]::Max(1.0, ($baseLimit + $bLimit)) * 100.0
                } else {
                    $trayQuota = "包" + (Format-Usd $bLeft)
                    $TopQuotaText.Text = ("包 " + (Format-Usd $bLeft))
                    $activeRemainPct = $bRemPct
                }
            } else {
                $BoosterBlock.Visibility = "Collapsed"
                $trayQuota = "剩" + (Format-Usd $baseLeft)
                $TopQuotaText.Text = ("剩 " + (Format-Usd $baseLeft))
            }

            $CompactBarFill.Width = [Math]::Round($barMaxWidth * $activeRemainPct / 100.0)
            $compactColor = if ($activeRemainPct -le 15) { "#EF4444" } elseif ($activeRemainPct -le 40) { "#F59E0B" } else { "#22C55E" }
            $CompactBarFill.Background = Brush-FromHex $compactColor
            $TopQuotaText.Foreground   = Brush-FromHex $compactColor
        } else {
            $TopQuotaText.Text = "无额度卡"
            $trayQuota = "无额度"
        }

        if ($uResp) {
            $cost = if ($null -ne $uResp.cost) { [double]$uResp.cost } else { 0.0 }
            $calls = if ($null -ne $uResp.calls) { [int]$uResp.calls } else { 0 }
            $errs  = if ($null -ne $uResp.errors) { [int]$uResp.errors } else { 0 }
            $hitPct = if ($null -ne $uResp.cache_hit_rate) { [double]$uResp.cache_hit_rate * 100.0 } else { 0.0 }

            $TopCostText.Text  = ("今日 " + (Format-Usd $cost))
            $TopCacheText.Text = ("缓存 {0:0.0}%" -f $hitPct)
            $UsageSummaryRight.Text = ("{0} · {1}次 · 缓存 {2:0.0}% · {3}错" -f (Format-Usd $cost), $calls, $hitPct, $errs)
            Set-TrayTip $tray ("Magpie HUD · {0} · 今日{1} · 缓存{2:0}%" -f $trayQuota, (Format-Usd $cost), $hitPct)

            $acctCosts = @{}
            $acctCalls = @{}
            foreach ($acct in $script:Accounts) {
                $acctCosts[$acct.provider] = 0.0
                $acctCalls[$acct.provider] = 0
            }
            if ($uResp.accounts) {
                foreach ($a in $uResp.accounts) {
                    $prov = [string]$a.provider
                    if ($acctCosts.ContainsKey($prov)) {
                        $acctCosts[$prov] += [double]$a.cost
                        $acctCalls[$prov] += [int]$a.calls
                    }
                }
            }
            $p0 = $script:Accounts[0].provider
            $p1 = $script:Accounts[1].provider
            $AcctPrimaryText.Text = ("{0}  ({1}次)" -f (Format-Usd $acctCosts[$p0]), $acctCalls[$p0])
            $AcctSecondaryText.Text = ("{0}  ({1}次)" -f (Format-Usd $acctCosts[$p1]), $acctCalls[$p1])

            $ModelsPanel.Children.Clear()
            if ($uResp.models) {
                $topModels = $uResp.models | Sort-Object -Property cost -Descending | Select-Object -First 4
                foreach ($m in $topModels) {
                    $den = [double]$m.input + [double]$m.cache_read + [double]$m.cache_write
                    $mHit = if ($den -gt 0) { ([double]$m.cache_read / $den) * 100.0 } else { 0.0 }

                    $row = New-Object System.Windows.Controls.Grid
                    $row.Margin = New-Object System.Windows.Thickness(0, 1.5, 0, 1.5)
                    $c1 = New-Object System.Windows.Controls.ColumnDefinition; $c1.Width = New-Object System.Windows.GridLength(1, [System.Windows.GridUnitType]::Star)
                    $c2 = New-Object System.Windows.Controls.ColumnDefinition; $c2.Width = [System.Windows.GridLength]::Auto
                    $c3 = New-Object System.Windows.Controls.ColumnDefinition; $c3.Width = [System.Windows.GridLength]::Auto
                    $row.ColumnDefinitions.Add($c1); $row.ColumnDefinitions.Add($c2); $row.ColumnDefinitions.Add($c3)

                    $tbName = New-Object System.Windows.Controls.TextBlock
                    $tbName.Text = Short-Model $m.id
                    $tbName.Foreground = Brush-FromHex "#CBD5E1"
                    $tbName.FontSize = 11
                    [System.Windows.Controls.Grid]::SetColumn($tbName, 0)

                    $tbMeta = New-Object System.Windows.Controls.TextBlock
                    $tbMeta.Text = ("{0}次 · {1:0}%" -f [int]$m.calls, $mHit)
                    $tbMeta.Foreground = Brush-FromHex "#64748B"
                    $tbMeta.FontSize = 10.5
                    $tbMeta.Margin = New-Object System.Windows.Thickness(6, 0, 8, 0)
                    [System.Windows.Controls.Grid]::SetColumn($tbMeta, 1)

                    $tbCost = New-Object System.Windows.Controls.TextBlock
                    $tbCost.Text = Format-Usd $m.cost
                    $tbCost.Foreground = Brush-FromHex "#E2E8F0"
                    $tbCost.FontSize = 11
                    $tbCost.FontWeight = "SemiBold"
                    [System.Windows.Controls.Grid]::SetColumn($tbCost, 2)

                    $row.Children.Add($tbName) | Out-Null
                    $row.Children.Add($tbMeta) | Out-Null
                    $row.Children.Add($tbCost) | Out-Null
                    $ModelsPanel.Children.Add($row) | Out-Null
                }
            }
        }
        $FooterText.Text = ("更新于 " + (Get-Date -Format "HH:mm:ss"))
        Reassert-Topmost
    } catch {
        $StatusDot.Fill = Brush-FromHex "#EF4444"
        $TopQuotaText.Text = "Magpie 未连接"
        $TopQuotaText.Foreground = Brush-FromHex "#F87171"
        $FooterText.Text = ("重试中… " + (Get-Date -Format "HH:mm:ss"))
        Set-TrayTip $tray "Magpie HUD · 网关未连接"
    }
}

# Card Context menu
$menu = New-Object System.Windows.Controls.ContextMenu

$miRefresh = New-Object System.Windows.Controls.MenuItem; $miRefresh.Header = "立即刷新"
$miRefresh.Add_Click({ Update-Data })

$miToggle = New-Object System.Windows.Controls.MenuItem; $miToggle.Header = "展开 / 收起面板"
$miToggle.Add_Click({ $script:Expanded = -not $script:Expanded; Apply-ExpandState; Save-HudState $window })

$miHide = New-Object System.Windows.Controls.MenuItem; $miHide.Header = "隐藏到托盘"
$miHide.Add_Click({ Hide-Hud })

$miTop = New-Object System.Windows.Controls.MenuItem; $miTop.Header = "保持置顶"; $miTop.IsCheckable = $true; $miTop.IsChecked = $window.Topmost
$miTop.Add_Click({
    $window.Topmost = $miTop.IsChecked
    $tmiTop.Checked = $miTop.IsChecked
    if ($window.Topmost) { Reassert-Topmost }
    Save-HudState $window
})

$miAlpha = New-Object System.Windows.Controls.MenuItem; $miAlpha.Header = "透明度"
foreach ($pair in @( @("95%（清晰）", 0.95), @("90%（默认）", 0.90), @("75%（半透）", 0.75) )) {
    $sub = New-Object System.Windows.Controls.MenuItem
    $sub.Header = $pair[0]
    $val = $pair[1]
    $sub.Add_Click({ Apply-Alpha $val; Save-HudState $window }.GetNewClosure())
    $miAlpha.Items.Add($sub) | Out-Null
}

$miOpenMagpie = New-Object System.Windows.Controls.MenuItem; $miOpenMagpie.Header = "打开 Magpie 主窗口"
$miOpenMagpie.Add_Click({ Open-Magpie })

$miExit = New-Object System.Windows.Controls.MenuItem; $miExit.Header = "退出悬浮条"
$miExit.Add_Click({ Exit-Hud })

$menu.Items.Add($miRefresh) | Out-Null
$menu.Items.Add($miToggle) | Out-Null
$menu.Items.Add($miHide) | Out-Null
$menu.Items.Add($miTop) | Out-Null
$menu.Items.Add($miAlpha) | Out-Null
$menu.Items.Add((New-Object System.Windows.Controls.Separator)) | Out-Null
$menu.Items.Add($miOpenMagpie) | Out-Null
$menu.Items.Add($miExit) | Out-Null
$CardBorder.ContextMenu = $menu

# Drag to move & double-click to toggle
$CardBorder.Add_MouseLeftButtonDown({
    param($s, $e)
    if ($e.ClickCount -eq 2) {
        $script:Expanded = -not $script:Expanded
        Apply-ExpandState
        Save-HudState $window
    } else {
        try {
            $window.DragMove()
            Save-HudState $window
        } catch {}
    }
})

$ToggleBtn.Add_Click({
    $script:Expanded = -not $script:Expanded
    Apply-ExpandState
    Save-HudState $window
})

# X button hides to tray cleanly (app stays alive via OnExplicitShutdown!)
$CloseBtn.Add_Click({
    Save-HudState $window
    Hide-Hud
})

$window.Add_Closing({
    param($s, $e)
    if (-not $script:ReallyExit) {
        $e.Cancel = $true
        Hide-Hud
    }
})

$window.Add_SourceInitialized({
    try {
        $helper = New-Object System.Windows.Interop.WindowInteropHelper($window)
        $script:Hwnd = $helper.Handle
        $ex = [HudWin32]::GetWindowLong($script:Hwnd, [HudWin32]::GWL_EXSTYLE)
        [HudWin32]::SetWindowLong($script:Hwnd, [HudWin32]::GWL_EXSTYLE, ($ex -bor [HudWin32]::WS_EX_TOOLWINDOW)) | Out-Null
    } catch {
        Write-HudLog ("SourceInitialized err: " + $_.Exception.Message)
    }
})

$window.Add_StateChanged({
    if ($window.WindowState -eq "Minimized") {
        $window.WindowState = "Normal"
        Reassert-Topmost
    }
})

$timer = New-Object System.Windows.Threading.DispatcherTimer
$timer.Interval = [TimeSpan]::FromSeconds($script:PollSeconds)
$timer.Add_Tick({ Update-Data })
$timer.Start()

$window.Add_ContentRendered({ Update-Data })

$app.Add_DispatcherUnhandledException({
    param($s, $e)
    Write-HudLog ("Dispatcher err: " + $e.Exception.ToString())
    $e.Handled = $true
})

try {
    $window.Show()
    $app.Run() | Out-Null
} catch {
    Write-HudLog ("AppRun err: " + $_.Exception.ToString())
} finally {
    try { $timer.Stop() } catch {}
    try { $tray.Visible = $false; $tray.Dispose() } catch {}
    try { $mutex.ReleaseMutex() } catch {}
    try { $mutex.Dispose() } catch {}
}
