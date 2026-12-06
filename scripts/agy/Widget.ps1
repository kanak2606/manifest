#requires -Version 5.1
<#
.SYNOPSIS
    Antigravity Quota - Windows 11 Liquid Glass Desktop Widget
    Uses native Windows 11 DWM Acrylic backdrop + rounded corners + WPF glassmorphism,
    and reads live data from Check.py (--check --json).
#>

param(
    [switch]$SmokeTest
)

$ErrorActionPreference = "Stop"

Add-Type -AssemblyName PresentationFramework
Add-Type -AssemblyName PresentationCore
Add-Type -AssemblyName WindowsBase
Add-Type -AssemblyName System.Web.Extensions

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$CheckPyPath = Join-Path $ScriptDir "Check.py"
$RepoRoot = Split-Path -Parent (Split-Path -Parent $ScriptDir)
$StateDir = Join-Path (Join-Path $RepoRoot "data") "agy_accounts"
$StateFile = Join-Path $StateDir ".widget_state.json"

# Native Windows 11 DWM & Window positioning helpers
$NativeWinCode = @"
using System;
using System.Runtime.InteropServices;

public static class LiquidGlassNative {
    [StructLayout(LayoutKind.Sequential)]
    public struct MARGINS {
        public int cxLeftWidth;
        public int cxRightWidth;
        public int cyTopHeight;
        public int cyBottomHeight;
    }

    [DllImport("dwmapi.dll")]
    public static extern int DwmExtendFrameIntoClientArea(IntPtr hWnd, ref MARGINS pMarInset);

    [DllImport("dwmapi.dll")]
    public static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int attrValue, int attrSize);

    [DllImport("user32.dll", SetLastError = true)]
    public static extern int GetWindowLong(IntPtr hWnd, int nIndex);

    [DllImport("user32.dll", SetLastError = true)]
    public static extern int SetWindowLong(IntPtr hWnd, int nIndex, int dwNewLong);

    [DllImport("user32.dll", SetLastError = true)]
    public static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);

    public const int GWL_EXSTYLE = -20;
    public const int WS_EX_TOOLWINDOW = 0x00000080;
    public const int WS_EX_NOACTIVATE = 0x08000000;

    public const int DWMWA_USE_IMMERSIVE_DARK_MODE = 20;
    public const int DWMWA_WINDOW_CORNER_PREFERENCE = 33;
    public const int DWMWA_BORDER_COLOR = 34;
    public const int DWMWA_SYSTEMBACKDROP_TYPE = 38;

    public const int DWMWCP_ROUND = 2;
    public const int DWMSBT_TRANSIENTWINDOW = 3; // Acrylic

    public static readonly IntPtr HWND_BOTTOM = new IntPtr(1);
    public static readonly IntPtr HWND_TOPMOST = new IntPtr(-1);
    public static readonly IntPtr HWND_NOTOPMOST = new IntPtr(-2);

    public const uint SWP_NOSIZE = 0x0001;
    public const uint SWP_NOMOVE = 0x0002;
    public const uint SWP_NOACTIVATE = 0x0010;

    public static void ApplyLiquidGlass(IntPtr hwnd) {
        int dark = 1;
        DwmSetWindowAttribute(hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, ref dark, sizeof(int));

        int corner = DWMWCP_ROUND;
        DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ref corner, sizeof(int));

        // Subtle cool-white translucent border (#40FFFFFF in COLORREF 0x00BBGGRR -> subtle slate)
        int borderColor = 0x004A3F3A;
        DwmSetWindowAttribute(hwnd, DWMWA_BORDER_COLOR, ref borderColor, sizeof(int));

        int backdrop = DWMSBT_TRANSIENTWINDOW;
        DwmSetWindowAttribute(hwnd, DWMWA_SYSTEMBACKDROP_TYPE, ref backdrop, sizeof(int));

        MARGINS margins = new MARGINS { cxLeftWidth = -1, cxRightWidth = -1, cyTopHeight = -1, cyBottomHeight = -1 };
        DwmExtendFrameIntoClientArea(hwnd, ref margins);

        // Hide from Alt+Tab
        int exStyle = GetWindowLong(hwnd, GWL_EXSTYLE);
        SetWindowLong(hwnd, GWL_EXSTYLE, exStyle | WS_EX_TOOLWINDOW);
    }

    public static void SetZOrder(IntPtr hwnd, string mode) {
        if (mode == "top") {
            SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE);
        } else if (mode == "desktop") {
            SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE);
            SetWindowPos(hwnd, HWND_BOTTOM, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE);
        } else {
            SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE);
        }
    }
}
"@

Add-Type -TypeDefinition $NativeWinCode -ErrorAction SilentlyContinue

function Load-WidgetState {
    $workArea = [System.Windows.SystemParameters]::WorkArea
    $defaultLeft = [Math]::Max(20, $workArea.Right - 420)
    $defaultTop = 28
    $defaults = @{
        left = $defaultLeft
        top = $defaultTop
        compact = $false
        hideExhausted = $false
        pinMode = "normal" # "normal", "top", "desktop"
    }
    if (Test-Path $StateFile) {
        try {
            $raw = Get-Content -Path $StateFile -Raw -Encoding UTF8 | ConvertFrom-Json
            if ($null -ne $raw.left) { $defaults.left = [double]$raw.left }
            if ($null -ne $raw.top) { $defaults.top = [double]$raw.top }
            if ($null -ne $raw.compact) { $defaults.compact = [bool]$raw.compact }
            if ($null -ne $raw.hideExhausted) { $defaults.hideExhausted = [bool]$raw.hideExhausted }
            if ($raw.pinMode) { $defaults.pinMode = [string]$raw.pinMode }
        } catch {}
    }
    # Keep within screen bounds
    if ($defaults.left -lt $workArea.Left -or $defaults.left -gt ($workArea.Right - 120)) {
        $defaults.left = $defaultLeft
    }
    if ($defaults.top -lt $workArea.Top -or $defaults.top -gt ($workArea.Bottom - 100)) {
        $defaults.top = $defaultTop
    }
    return $defaults
}

function Save-WidgetState($state) {
    try {
        if (-not (Test-Path $StateDir)) { New-Item -ItemType Directory -Path $StateDir -Force | Out-Null }
        $state | ConvertTo-Json | Set-Content -Path $StateFile -Encoding UTF8
    } catch {}
}

$state = Load-WidgetState

[xml]$xaml = @"
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
        xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
        Title="Antigravity Quota"
        Width="396"
        SizeToContent="Height"
        WindowStyle="None"
        ResizeMode="NoResize"
        ShowInTaskbar="False"
        Background="Transparent"
        FontFamily="Segoe UI Variable Text, Segoe UI">
    <WindowChrome.WindowChrome>
        <WindowChrome CaptionHeight="0"
                      CornerRadius="18"
                      GlassFrameThickness="-1"
                      ResizeBorderThickness="0"
                      UseAeroCaptionButtons="False"/>
    </WindowChrome.WindowChrome>

    <Window.Resources>
        <Style x:Key="GlassBtn" TargetType="Button">
            <Setter Property="Background" Value="#1CFFFFFF"/>
            <Setter Property="Foreground" Value="#E6FFFFFF"/>
            <Setter Property="BorderBrush" Value="#30FFFFFF"/>
            <Setter Property="BorderThickness" Value="1"/>
            <Setter Property="FontSize" Value="11.5"/>
            <Setter Property="Padding" Value="7,3"/>
            <Setter Property="Cursor" Value="Hand"/>
            <Setter Property="Template">
                <Setter.Value>
                    <ControlTemplate TargetType="Button">
                        <Border x:Name="Bd"
                                Background="{TemplateBinding Background}"
                                BorderBrush="{TemplateBinding BorderBrush}"
                                BorderThickness="{TemplateBinding BorderThickness}"
                                CornerRadius="8"
                                Padding="{TemplateBinding Padding}">
                            <ContentPresenter HorizontalAlignment="Center" VerticalAlignment="Center"/>
                        </Border>
                        <ControlTemplate.Triggers>
                            <Trigger Property="IsMouseOver" Value="True">
                                <Setter TargetName="Bd" Property="Background" Value="#36FFFFFF"/>
                                <Setter TargetName="Bd" Property="BorderBrush" Value="#55FFFFFF"/>
                            </Trigger>
                            <Trigger Property="IsPressed" Value="True">
                                <Setter TargetName="Bd" Property="Background" Value="#24FFFFFF"/>
                            </Trigger>
                        </ControlTemplate.Triggers>
                    </ControlTemplate>
                </Setter.Value>
            </Setter>
        </Style>

        <Style x:Key="CleanScrollBar" TargetType="ScrollBar">
            <Setter Property="Width" Value="5"/>
            <Setter Property="Background" Value="Transparent"/>
        </Style>
    </Window.Resources>

    <!-- Outer Liquid Glass Shell -->
    <Border CornerRadius="16" BorderThickness="1" Padding="14,12,14,11">
        <Border.Background>
            <LinearGradientBrush StartPoint="0,0" EndPoint="1,1">
                <GradientStop Color="#66141926" Offset="0.0"/>
                <GradientStop Color="#4C0E131E" Offset="0.55"/>
                <GradientStop Color="#62181E2E" Offset="1.0"/>
            </LinearGradientBrush>
        </Border.Background>
        <Border.BorderBrush>
            <LinearGradientBrush StartPoint="0,0" EndPoint="1,1">
                <GradientStop Color="#6EFFFFFF" Offset="0.0"/>
                <GradientStop Color="#22FFFFFF" Offset="0.45"/>
                <GradientStop Color="#44FFFFFF" Offset="1.0"/>
            </LinearGradientBrush>
        </Border.BorderBrush>

        <StackPanel>
            <!-- Top Specular Highlight Accent -->
            <Border Height="1" Margin="10,-11,10,9" Opacity="0.65">
                <Border.Background>
                    <LinearGradientBrush StartPoint="0,0" EndPoint="1,0">
                        <GradientStop Color="#00FFFFFF" Offset="0"/>
                        <GradientStop Color="#CCFFFFFF" Offset="0.5"/>
                        <GradientStop Color="#00FFFFFF" Offset="1"/>
                    </LinearGradientBrush>
                </Border.Background>
            </Border>

            <!-- Header Bar -->
            <Grid Margin="0,0,0,10">
                <Grid.ColumnDefinitions>
                    <ColumnDefinition Width="*"/>
                    <ColumnDefinition Width="Auto"/>
                </Grid.ColumnDefinitions>

                <StackPanel Orientation="Horizontal" VerticalAlignment="Center">
                    <Ellipse x:Name="StatusDot" Width="8" Height="8" Fill="#34D399" Margin="0,0,8,0"/>
                    <TextBlock Text="ANTIGRAVITY" FontSize="12" FontWeight="SemiBold" Foreground="#F2FFFFFF"/>
                    <Border Background="#1EFFFFFF" BorderBrush="#2EFFFFFF" BorderThickness="1" CornerRadius="6" Padding="6,1.5" Margin="8,0,0,0">
                        <TextBlock x:Name="FxBadge" Text="₹93.07/$" FontSize="10" Foreground="#CCFFFFFF"/>
                    </Border>
                </StackPanel>

                <StackPanel Grid.Column="1" Orientation="Horizontal">
                    <Button x:Name="PinBtn" Style="{StaticResource GlassBtn}" Content="Pin" ToolTip="Cycle Pin Mode: Normal / Always on Top / Desktop" Margin="0,0,5,0"/>
                    <Button x:Name="CompactBtn" Style="{StaticResource GlassBtn}" Content="Compact" ToolTip="Toggle Compact / Detailed view" Margin="0,0,5,0"/>
                    <Button x:Name="RefreshBtn" Style="{StaticResource GlassBtn}" Content="↻" ToolTip="Refresh Quota Now" Padding="8,2" Margin="0,0,5,0"/>
                    <Button x:Name="CloseBtn" Style="{StaticResource GlassBtn}" Content="✕" ToolTip="Close Widget" Padding="7,2"/>
                </StackPanel>
            </Grid>

            <!-- Hero Summary Card (Always Visible) -->
            <Border CornerRadius="12" BorderThickness="1" Padding="11,9" Margin="0,0,0,8">
                <Border.Background>
                    <LinearGradientBrush StartPoint="0,0" EndPoint="1,1">
                        <GradientStop Color="#26FFFFFF" Offset="0"/>
                        <GradientStop Color="#12FFFFFF" Offset="1"/>
                    </LinearGradientBrush>
                </Border.Background>
                <Border.BorderBrush>
                    <LinearGradientBrush StartPoint="0,0" EndPoint="1,1">
                        <GradientStop Color="#48FFFFFF" Offset="0"/>
                        <GradientStop Color="#18FFFFFF" Offset="1"/>
                    </LinearGradientBrush>
                </Border.BorderBrush>

                <StackPanel>
                    <Grid>
                        <Grid.ColumnDefinitions>
                            <ColumnDefinition Width="*"/>
                            <ColumnDefinition Width="10"/>
                            <ColumnDefinition Width="*"/>
                        </Grid.ColumnDefinitions>

                        <!-- Tokens Metric -->
                        <StackPanel Grid.Column="0">
                            <TextBlock Text="THIS WEEK TOKENS" FontSize="9.5" FontWeight="SemiBold" Foreground="#99FFFFFF"/>
                            <TextBlock x:Name="TotalTokensText" Text="..." FontSize="20" FontWeight="Bold" Foreground="#FFFFFFFF" Margin="0,1,0,0"/>
                            <TextBlock x:Name="TotalTokensRange" Text="Loading..." FontSize="10" Foreground="#A6FFFFFF"/>
                        </StackPanel>

                        <!-- Amount Metric -->
                        <StackPanel Grid.Column="2">
                            <TextBlock Text="THIS WEEK BURN ($ / ₹)" FontSize="9.5" FontWeight="SemiBold" Foreground="#99FFFFFF"/>
                            <TextBlock x:Name="TotalCostText" Text="..." FontSize="18" FontWeight="Bold" Foreground="#FF7DD3FC" Margin="0,2,0,0"/>
                            <TextBlock x:Name="TotalCapText" Text="of ... cap" FontSize="10" Foreground="#A6FFFFFF"/>
                        </StackPanel>
                    </Grid>

                    <!-- Combined Progress Capsule -->
                    <Grid Margin="0,9,0,4">
                        <Border Height="6" CornerRadius="3" Background="#24FFFFFF"/>
                        <Border x:Name="TotalBurnBar" Height="6" CornerRadius="3" HorizontalAlignment="Left" Width="0">
                            <Border.Background>
                                <LinearGradientBrush StartPoint="0,0" EndPoint="1,0">
                                    <GradientStop Color="#38BDF8" Offset="0"/>
                                    <GradientStop Color="#818CF8" Offset="0.6"/>
                                    <GradientStop Color="#F472B6" Offset="1"/>
                                </LinearGradientBrush>
                            </Border.Background>
                        </Border>
                    </Grid>

                    <Grid>
                        <TextBlock x:Name="AccountsSummaryText" Text="Fetching accounts..." FontSize="10.5" Foreground="#D0FFFFFF"/>
                        <TextBlock x:Name="RemainingValueText" Text="" FontSize="10.5" Foreground="#6EE7B7" HorizontalAlignment="Right"/>
                    </Grid>
                </StackPanel>
            </Border>

            <!-- Detailed Accounts Section (Hidden in Compact Mode) -->
            <StackPanel x:Name="DetailsSection">
                <Grid Margin="2,0,2,6">
                    <TextBlock Text="ACCOUNTS" FontSize="10" FontWeight="SemiBold" Foreground="#99FFFFFF" VerticalAlignment="Center"/>
                    <Button x:Name="FilterBtn" Style="{StaticResource GlassBtn}" Content="Showing All" FontSize="10" Padding="7,2" HorizontalAlignment="Right"/>
                </Grid>

                <ScrollViewer MaxHeight="390" VerticalScrollBarVisibility="Auto" HorizontalScrollBarVisibility="Disabled">
                    <StackPanel x:Name="AccountsListPanel"/>
                </ScrollViewer>
            </StackPanel>

            <!-- Footer -->
            <Grid Margin="2,7,2,0">
                <TextBlock x:Name="FooterStatusText" Text="Starting..." FontSize="9.5" Foreground="#8CFFFFFF"/>
                <TextBlock Text="Drag anywhere" FontSize="9.5" Foreground="#66FFFFFF" HorizontalAlignment="Right"/>
            </Grid>
        </StackPanel>
    </Border>
</Window>
"@

$reader = New-Object System.Xml.XmlNodeReader $xaml
$window = [Windows.Markup.XamlReader]::Load($reader)

# Controls
$StatusDot = $window.FindName("StatusDot")
$FxBadge = $window.FindName("FxBadge")
$PinBtn = $window.FindName("PinBtn")
$CompactBtn = $window.FindName("CompactBtn")
$RefreshBtn = $window.FindName("RefreshBtn")
$CloseBtn = $window.FindName("CloseBtn")
$TotalTokensText = $window.FindName("TotalTokensText")
$TotalTokensRange = $window.FindName("TotalTokensRange")
$TotalCostText = $window.FindName("TotalCostText")
$TotalCapText = $window.FindName("TotalCapText")
$TotalBurnBar = $window.FindName("TotalBurnBar")
$AccountsSummaryText = $window.FindName("AccountsSummaryText")
$RemainingValueText = $window.FindName("RemainingValueText")
$DetailsSection = $window.FindName("DetailsSection")
$FilterBtn = $window.FindName("FilterBtn")
$AccountsListPanel = $window.FindName("AccountsListPanel")
$FooterStatusText = $window.FindName("FooterStatusText")

$window.Left = $state.left
$window.Top = $state.top

$script:lastResults = @()
$script:isFetching = $false

function New-Brush($hex) {
    return (New-Object System.Windows.Media.BrushConverter).ConvertFromString($hex)
}

function Format-Tok($valM) {
    if ($null -eq $valM) { return "-" }
    $v = [double]$valM
    if ($v -ge 1000.0) { return ("~{0:N2}B" -f ($v / 1000.0)) }
    return ("~{0:N1}M" -f $v)
}

function Format-Inr($val) {
    return ("₹{0:N0}" -f [Math]::Round([double]$val))
}

function Apply-UiState {
    if ($state.compact) {
        $DetailsSection.Visibility = [System.Windows.Visibility]::Collapsed
        $CompactBtn.Content = "Expand"
    } else {
        $DetailsSection.Visibility = [System.Windows.Visibility]::Visible
        $CompactBtn.Content = "Compact"
    }

    if ($state.hideExhausted) {
        $FilterBtn.Content = "Active Only"
    } else {
        $FilterBtn.Content = "Showing All"
    }

    switch ($state.pinMode) {
        "top" {
            $PinBtn.Content = "On Top"
            $PinBtn.Background = New-Brush "#3838BDF8"
        }
        "desktop" {
            $PinBtn.Content = "Desktop"
            $PinBtn.Background = New-Brush "#3834D399"
        }
        default {
            $PinBtn.Content = "Normal"
            $PinBtn.Background = New-Brush "#1CFFFFFF"
        }
    }

    $hwnd = (New-Object System.Windows.Interop.WindowInteropHelper $window).Handle
    if ($hwnd -ne [IntPtr]::Zero) {
        [LiquidGlassNative]::SetZOrder($hwnd, $state.pinMode)
    }
}

function Render-Accounts($results) {
    $AccountsListPanel.Children.Clear()
    if (-not $results -or $results.Count -eq 0) { return }

    $valid = @($results | Where-Object { $null -eq $_.error })
    $fx = 93.07
    if ($valid.Count -gt 0 -and $valid[0].usage -and $valid[0].usage.usdToInr) {
        $fx = [double]$valid[0].usage.usdToInr
    }
    $FxBadge.Text = ("₹{0:N2}/$" -f $fx)

    $totTokLow = 0.0; $totTokMid = 0.0; $totTokHigh = 0.0
    $totUsdMid = 0.0; $fullUsdMid = 0.0
    $exhaustedCount = 0

    foreach ($r in $valid) {
        $u = $r.usage
        $totTokLow += [double]$u.estTokensMLow
        $totTokMid += [double]$u.estTokensM
        $totTokHigh += [double]$u.estTokensMHigh
        $totUsdMid += [double]$u.estUsd
        $fullUsdMid += [double]$u.fullWeekUsd
        if ([int]$u.weeklyPools -gt 0 -and [int]$u.weeklyPoolsExhausted -eq [int]$u.weeklyPools) {
            $exhaustedCount++
        }
    }

    $totInrMid = $totUsdMid * $fx
    $fullInrMid = $fullUsdMid * $fx
    $remUsd = [Math]::Max(0.0, $fullUsdMid - $totUsdMid)
    $remInr = [Math]::Max(0.0, $fullInrMid - $totInrMid)
    $activeCount = $valid.Count - $exhaustedCount

    $TotalTokensText.Text = Format-Tok $totTokMid
    $TotalTokensRange.Text = ("{0} – {1} cached" -f (Format-Tok $totTokLow), (Format-Tok $totTokHigh))
    $TotalCostText.Text = ("`${0:N2} / {1}" -f $totUsdMid, (Format-Inr $totInrMid))
    $TotalCapText.Text = ("of `${0:N0} ({1}) cap" -f $fullUsdMid, (Format-Inr $fullInrMid))

    $pctBurned = if ($fullUsdMid -gt 0) { [Math]::Min(1.0, $totUsdMid / $fullUsdMid) } else { 0.0 }
    $TotalBurnBar.Width = [Math]::Round(342 * $pctBurned)

    $AccountsSummaryText.Text = ("{0} active · {1} exhausted (of {2})" -f $activeCount, $exhaustedCount, $valid.Count)
    $RemainingValueText.Text = ("~`${0:N2} ({1}) left" -f $remUsd, (Format-Inr $remInr))

    if ($activeCount -gt 0) {
        $StatusDot.Fill = New-Brush "#34D399"
    } else {
        $StatusDot.Fill = New-Brush "#FB7185"
    }

    foreach ($r in $results) {
        if ($r.error) { continue }
        $u = $r.usage
        $isExhausted = ([int]$u.weeklyPools -gt 0 -and [int]$u.weeklyPoolsExhausted -eq [int]$u.weeklyPools)
        if ($state.hideExhausted -and $isExhausted) { continue }

        $card = New-Object System.Windows.Controls.Border
        $card.CornerRadius = New-Object System.Windows.CornerRadius 10
        $card.BorderThickness = New-Object System.Windows.Thickness 1
        $card.Padding = New-Object System.Windows.Thickness 10, 7, 10, 7
        $card.Margin = New-Object System.Windows.Thickness 0, 0, 4, 6
        $card.Background = New-Brush $(if ($isExhausted) { "#10FFFFFF" } else { "#1CFFFFFF" })
        $card.BorderBrush = New-Brush $(if ($isExhausted) { "#1AFFFFFF" } else { "#2EFFFFFF" })

        $cardStack = New-Object System.Windows.Controls.StackPanel

        # Row 1: Email + Tier + Weekly Cost
        $topGrid = New-Object System.Windows.Controls.Grid
        $c1 = New-Object System.Windows.Controls.ColumnDefinition; $c1.Width = "*"
        $c2 = New-Object System.Windows.Controls.ColumnDefinition; $c2.Width = "Auto"
        $topGrid.ColumnDefinitions.Add($c1)
        $topGrid.ColumnDefinitions.Add($c2)

        $leftPanel = New-Object System.Windows.Controls.StackPanel
        $leftPanel.Orientation = "Horizontal"

        $emailTb = New-Object System.Windows.Controls.TextBlock
        $shortEmail = ([string]$r.email) -replace "@gmail\.com$", ""
        if ($shortEmail.Length -gt 20) { $shortEmail = $shortEmail.Substring(0, 19) + "…" }
        $emailTb.Text = $shortEmail
        $emailTb.ToolTip = [string]$r.email
        $emailTb.FontSize = 11.5
        $emailTb.FontWeight = "SemiBold"
        $emailTb.Foreground = New-Brush $(if ($isExhausted) { "#99FFFFFF" } else { "#F2FFFFFF" })
        $leftPanel.Children.Add($emailTb) | Out-Null

        $tierShort = ([string]$r.tier) -replace "Antigravity Starter Quota", "Starter" -replace "Google AI Pro · Trial", "Pro Trial" -replace "Google AI Pro", "Pro"
        $tierPill = New-Object System.Windows.Controls.Border
        $tierPill.CornerRadius = New-Object System.Windows.CornerRadius 5
        $tierPill.Padding = New-Object System.Windows.Thickness 5, 1, 5, 1
        $tierPill.Margin = New-Object System.Windows.Thickness 6, 0, 0, 0
        $tierPill.Background = New-Brush $(if ($tierShort -eq "Pro") { "#3838BDF8" } elseif ($tierShort -eq "Pro Trial") { "#38A78BFA" } else { "#1FFFFFFF" })
        $tierTb = New-Object System.Windows.Controls.TextBlock
        $tierTb.Text = $tierShort
        $tierTb.FontSize = 9.5
        $tierTb.Foreground = New-Brush "#E6FFFFFF"
        $tierPill.Child = $tierTb
        $leftPanel.Children.Add($tierPill) | Out-Null

        $costTb = New-Object System.Windows.Controls.TextBlock
        $costTb.Text = ("{0} · `${1:N2} / {2}" -f (Format-Tok $u.estTokensM), [double]$u.estUsd, (Format-Inr $u.estInr))
        $costTb.FontSize = 10.5
        $costTb.FontWeight = "Medium"
        $costTb.Foreground = New-Brush $(if ($isExhausted) { "#88FFFFFF" } else { "#FF7DD3FC" })
        $costTb.VerticalAlignment = "Center"
        [System.Windows.Controls.Grid]::SetColumn($costTb, 1)

        $topGrid.Children.Add($leftPanel) | Out-Null
        $topGrid.Children.Add($costTb) | Out-Null
        $cardStack.Children.Add($topGrid) | Out-Null

        # Weekly Pool Bars
        $weeklyPools = @($r.quotas | Where-Object { ($_.window -like "*Weekly*") -or ($_.bucketId -like "*weekly*") })
        foreach ($q in $weeklyPools) {
            $pctLeft = [double]$q.percentLeft
            $usedPct = [double]$q.usedPercent
            $grpShort = ([string]$q.group) -replace " Models", "" -replace " and GPT models", ""

            $barMeta = New-Object System.Windows.Controls.Grid
            $barMeta.Margin = New-Object System.Windows.Thickness 0, 4, 0, 2

            $lbl = New-Object System.Windows.Controls.TextBlock
            $lbl.Text = ("{0} · {1:N1}% left ({2:N1}% used)" -f $grpShort, $pctLeft, $usedPct)
            $lbl.FontSize = 9.5
            $lbl.Foreground = New-Brush "#B8FFFFFF"

            $rst = New-Object System.Windows.Controls.TextBlock
            $rst.Text = ("↻ {0}" -f $q.resetIn)
            $rst.ToolTip = [string]$q.resetAt
            $rst.FontSize = 9.5
            $rst.Foreground = New-Brush "#90FFFFFF"
            $rst.HorizontalAlignment = "Right"

            $barMeta.Children.Add($lbl) | Out-Null
            $barMeta.Children.Add($rst) | Out-Null
            $cardStack.Children.Add($barMeta) | Out-Null

            $barHost = New-Object System.Windows.Controls.Grid
            $bgBar = New-Object System.Windows.Controls.Border
            $bgBar.Height = 4.5
            $bgBar.CornerRadius = New-Object System.Windows.CornerRadius 2.25
            $bgBar.Background = New-Brush "#20FFFFFF"
            $barHost.Children.Add($bgBar) | Out-Null

            $fillBar = New-Object System.Windows.Controls.Border
            $fillBar.Height = 4.5
            $fillBar.CornerRadius = New-Object System.Windows.CornerRadius 2.25
            $fillBar.HorizontalAlignment = "Left"
            $fillBar.Width = [Math]::Round(334 * ([Math]::Max(0.0, [Math]::Min(100.0, $pctLeft)) / 100.0))
            $fillColor = if ($pctLeft -ge 40) { "#34D399" } elseif ($pctLeft -gt 0) { "#FBBF24" } else { "#44FFFFFF" }
            $fillBar.Background = New-Brush $fillColor
            $barHost.Children.Add($fillBar) | Out-Null

            $cardStack.Children.Add($barHost) | Out-Null
        }

        $card.Child = $cardStack
        $AccountsListPanel.Children.Add($card) | Out-Null
    }
}

$script:activeFetch = $null

function Start-QuotaRefresh {
    if ($script:isFetching) { return }
    $script:isFetching = $true
    $RefreshBtn.IsEnabled = $false
    $FooterStatusText.Text = "Refreshing live quota & FX..."

    $rs = [RunspaceFactory]::CreateRunspace()
    $rs.Open()
    $ps = [PowerShell]::Create()
    $ps.Runspace = $rs
    $ps.AddScript({
        param($pyPath)
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = "python"
        $psi.Arguments = "`"$pyPath`" --check --json"
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.UseShellExecute = $false
        $psi.CreateNoWindow = $true
        $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
        $proc = [System.Diagnostics.Process]::Start($psi)
        $errTask = $proc.StandardError.ReadToEndAsync()
        $out = $proc.StandardOutput.ReadToEnd()
        $proc.WaitForExit()
        $err = $errTask.GetAwaiter().GetResult()
        return @{ code = $proc.ExitCode; out = $out; err = $err }
    }).AddArgument($CheckPyPath) | Out-Null

    $async = $ps.BeginInvoke()

    $pollTimer = New-Object System.Windows.Threading.DispatcherTimer
    $pollTimer.Interval = [TimeSpan]::FromMilliseconds(150)
    $script:activeFetch = @{
        ps = $ps
        rs = $rs
        async = $async
        timer = $pollTimer
    }

    $pollTimer.Add_Tick({
        $ctx = $script:activeFetch
        if ($null -eq $ctx -or -not $ctx.async.IsCompleted) { return }
        $ctx.timer.Stop()
        try {
            $res = $ctx.ps.EndInvoke($ctx.async)
            $rawOut = $res[0].out
            $idx = $rawOut.IndexOf("[")
            if ($idx -ge 0) {
                $jsonText = $rawOut.Substring($idx)
                $serializer = New-Object System.Web.Script.Serialization.JavaScriptSerializer
                $serializer.MaxJsonLength = 10485760
                $parsed = $serializer.DeserializeObject($jsonText)
                $script:lastResults = $parsed
                Render-Accounts $parsed
                $FooterStatusText.Text = ("Updated {0} · Auto-refresh 5m" -f (Get-Date -Format "hh:mm tt"))
                if ($SmokeTest) {
                    [Console]::WriteLine(("SMOKE_OK|Tokens={0}|Cost={1}|Summary={2}|Cards={3}|Footer={4}" -f $TotalTokensText.Text, $TotalCostText.Text, $AccountsSummaryText.Text, $AccountsListPanel.Children.Count, $FooterStatusText.Text))
                    $window.Close()
                }
            } else {
                $FooterStatusText.Text = "Refresh failed: no JSON output"
                if ($SmokeTest) {
                    [Console]::WriteLine(("SMOKE_FAIL|NoJson|Err={0}" -f $res[0].err))
                    $window.Close()
                }
            }
        } catch {
            $FooterStatusText.Text = ("Error: {0}" -f $_.Exception.Message)
            if ($SmokeTest) {
                [Console]::WriteLine(("SMOKE_ERR|{0}" -f $_.Exception.Message))
                $window.Close()
            }
        } finally {
            $ctx.ps.Dispose()
            $ctx.rs.Close()
            $ctx.rs.Dispose()
            $script:activeFetch = $null
            $RefreshBtn.IsEnabled = $true
            $script:isFetching = $false
        }
    })
    $pollTimer.Start()
}

# Wire up window glass & interactions
$window.Add_SourceInitialized({
    $hwndSource = [System.Windows.PresentationSource]::FromVisual($window)
    $hwndSource.CompositionTarget.BackgroundColor = [System.Windows.Media.Colors]::Transparent
    [LiquidGlassNative]::ApplyLiquidGlass($hwndSource.Handle)
    Apply-UiState
})

$window.Add_MouseLeftButtonDown({
    if ($_.ButtonState -eq [System.Windows.Input.MouseButtonState]::Pressed) {
        try { $window.DragMove() } catch {}
    }
})

$window.Add_LocationChanged({
    $state.left = [Math]::Round($window.Left)
    $state.top = [Math]::Round($window.Top)
    Save-WidgetState $state
})

$CompactBtn.Add_Click({
    $state.compact = -not $state.compact
    Save-WidgetState $state
    Apply-UiState
})

$FilterBtn.Add_Click({
    $state.hideExhausted = -not $state.hideExhausted
    Save-WidgetState $state
    Apply-UiState
    Render-Accounts $script:lastResults
})

$PinBtn.Add_Click({
    $state.pinMode = switch ($state.pinMode) {
        "normal" { "top" }
        "top" { "desktop" }
        default { "normal" }
    }
    Save-WidgetState $state
    Apply-UiState
})

$RefreshBtn.Add_Click({ Start-QuotaRefresh })
$CloseBtn.Add_Click({ $window.Close() })

# 5-minute lightweight background refresh timer
$autoTimer = New-Object System.Windows.Threading.DispatcherTimer
$autoTimer.Interval = [TimeSpan]::FromMinutes(5)
$autoTimer.Add_Tick({ Start-QuotaRefresh })
$autoTimer.Start()

$window.Add_Loaded({ Start-QuotaRefresh })
$window.Add_Closed({ $autoTimer.Stop() })

$window.ShowDialog() | Out-Null
