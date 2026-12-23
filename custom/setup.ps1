#Requires -Version 7.0
<#
.SYNOPSIS
    一键安装/修复 Windows-MCP 本地运行环境，并自动写入优化后的 MCP 客户端配置。
.DESCRIPTION
    - 基于仓库当前所在路径动态生成绝对路径，换电脑或移动盘符后重跑即可恢复。
    - 保持上游源码零改动，所有优化参数集中在 custom/settings.json（可建 custom/settings.local.json 做本机覆盖）。
    - 默认合并更新 Antigravity 的 ~/.gemini/config/mcp_config.json（UTF-8 无 BOM），并保留其他 MCP 服务及原文件备份。
.EXAMPLE
    .\custom\setup.ps1
    .\custom\setup.ps1 -ExportClients .\local-admin -AdminDesktop -GsudoPath C:\Tools\gsudo.exe
    .\custom\setup.ps1 -PrintSnippets
    .\custom\setup.ps1 -SkipWriteConfig
#>
param(
    [switch]$SkipWriteConfig,
    [switch]$SkipInstall,
    [switch]$SkipSkill,
    [switch]$PrintSnippets,
    [string]$AntigravityConfigPath = (Join-Path $HOME ".gemini\config\mcp_config.json"),
    [string]$AntigravitySkillDir = (Join-Path $HOME ".gemini\config\skills\windows-desktop-fast"),
    [string]$ExportClients,
    [switch]$AdminDesktop,
    [switch]$StandardDesktop,
    [string]$GsudoPath
)

$ErrorActionPreference = "Stop"
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

if ($StandardDesktop -and ($AdminDesktop -or $GsudoPath)) { throw '普通模式不能与管理员配置同时使用。' }
if ($ExportClients -and $PrintSnippets) { throw "请分开使用 -PrintSnippets 和 -ExportClients。" }
$CustomDir = $PSScriptRoot
$RepoRoot = Split-Path -Parent $CustomDir
$SettingsPath = Join-Path $CustomDir "settings.json"
$LocalSettingsPath = Join-Path $CustomDir "settings.local.json"
$ExePath = Join-Path $RepoRoot ".venv\Scripts\windows-mcp.exe"

if (-not (Test-Path -LiteralPath $SettingsPath)) {
    throw "未找到配置文件: $SettingsPath"
}

# 读取基础配置，并可选合并本机专属覆盖配置（settings.local.json 不入 Git）
$Settings = Get-Content -LiteralPath $SettingsPath -Raw -Encoding UTF8 | ConvertFrom-Json
$Language = if ($Settings.language) { [string]$Settings.language } else { "zh-CN" }
$ExcludeTools = @()
if ($Settings.excludeTools) {
    $ExcludeTools = @($Settings.excludeTools | Where-Object { -not [string]::IsNullOrWhiteSpace($_) })
}
$EnvMap = [ordered]@{}
if ($Settings.env) {
    foreach ($p in $Settings.env.PSObject.Properties) {
        $EnvMap[$p.Name] = [string]$p.Value
    }
}

if (Test-Path -LiteralPath $LocalSettingsPath) {
    Write-Host "检测到本机覆盖配置: $LocalSettingsPath"
    $Local = Get-Content -LiteralPath $LocalSettingsPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($Local.language) { $Language = [string]$Local.language }
    if ($null -ne $Local.excludeTools) {
        $ExcludeTools = @($Local.excludeTools | Where-Object { -not [string]::IsNullOrWhiteSpace($_) })
    }
    if ($Local.env) {
        foreach ($p in $Local.env.PSObject.Properties) {
            $EnvMap[$p.Name] = [string]$p.Value
        }
    }
}

# 安装或修复本地虚拟环境
if (-not $SkipInstall) {
    $uvCmd = Get-Command uv -ErrorAction SilentlyContinue
    if (-not $uvCmd) {
        throw "未找到 uv 命令，请先安装 uv：https://docs.astral.sh/uv/getting-started/installation/"
    }
    Write-Host "=== 同步本地虚拟环境 (uv sync --frozen --no-dev) ==="
    Push-Location $RepoRoot
    try {
        & $uvCmd.Source sync --frozen --no-dev
        if ($LASTEXITCODE -ne 0) {
            throw "uv sync 失败，退出码: $LASTEXITCODE"
        }
    } finally {
        Pop-Location
    }
}

if (-not (Test-Path -LiteralPath $ExePath)) {
    throw "未找到可执行文件: $ExePath（请勿传 -SkipInstall 或先运行 uv sync --frozen --no-dev）"
}

if ($ExportClients) {
    & (Join-Path $CustomDir 'export-clients.ps1') -OutputDir $ExportClients -AdminDesktop:$AdminDesktop -StandardDesktop:$StandardDesktop -GsudoPath $GsudoPath
    return
}

# 组装启动参数与非空环境变量
$ArgsList = @("serve", "--transport", "stdio", "--language", $Language)
if ($ExcludeTools.Count -gt 0) {
    $ArgsList += @("--exclude-tools", ($ExcludeTools -join ","))
}

$CleanEnv = [ordered]@{}
foreach ($k in $EnvMap.Keys) {
    if (-not [string]::IsNullOrWhiteSpace($EnvMap[$k])) {
        $CleanEnv[$k] = $EnvMap[$k]
    }
}

if (-not $StandardDesktop -and ($PrintSnippets -or -not $SkipWriteConfig)) {
    $entry = & (Join-Path $CustomDir 'export-clients.ps1') -AsEntry -GsudoPath $GsudoPath
    $ExePath = $entry.command
    $ArgsList = $entry.args
    $CleanEnv = $entry.env
}

# 写入 Antigravity mcp_config.json（UTF-8 无 BOM，保留其他 MCP 服务）
if (-not $SkipWriteConfig) {
    $ConfigDir = Split-Path -Parent $AntigravityConfigPath
    if (-not (Test-Path -LiteralPath $ConfigDir)) {
        New-Item -ItemType Directory -Path $ConfigDir -Force | Out-Null
    }

    $ConfigObj = [ordered]@{}
    if (Test-Path -LiteralPath $AntigravityConfigPath) {
        $BackupDir = Join-Path $CustomDir "backups"
        if (-not (Test-Path -LiteralPath $BackupDir)) {
            New-Item -ItemType Directory -Path $BackupDir -Force | Out-Null
        }
        $Stamp = Get-Date -Format "yyyyMMdd_HHmmss"
        $BackupFile = Join-Path $BackupDir "mcp_config.$Stamp.bak.json"
        Copy-Item -LiteralPath $AntigravityConfigPath -Destination $BackupFile -Force
        Write-Host "已备份原配置至: $BackupFile"

        $RawOld = Get-Content -LiteralPath $AntigravityConfigPath -Raw -Encoding UTF8
        if (-not [string]::IsNullOrWhiteSpace($RawOld)) {
            $ParsedOld = $RawOld | ConvertFrom-Json
            foreach ($prop in $ParsedOld.PSObject.Properties) {
                $ConfigObj[$prop.Name] = $prop.Value
            }
        }
    }

    $ServersObj = [ordered]@{}
    if ($ConfigObj.Contains("mcpServers") -and $null -ne $ConfigObj["mcpServers"]) {
        foreach ($prop in $ConfigObj["mcpServers"].PSObject.Properties) {
            $ServersObj[$prop.Name] = $prop.Value
        }
    }

    $ServersObj["windows-mcp"] = [ordered]@{
        command = $ExePath
        args    = $ArgsList
        env     = $CleanEnv
    }
    $ConfigObj["mcpServers"] = $ServersObj

    $JsonText = $ConfigObj | ConvertTo-Json -Depth 10
    $Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($AntigravityConfigPath, $JsonText + "`n", $Utf8NoBom)
    Write-Host "已更新 Antigravity 配置（UTF-8 无 BOM）: $AntigravityConfigPath"
}

# 同步安装极速控电脑技能（按需渐进式加载，平时零 token 开销）
$SourceSkill = Join-Path $CustomDir "skill\windows-desktop-fast\SKILL.md"
if (-not $SkipSkill -and (Test-Path -LiteralPath $SourceSkill)) {
    if (-not (Test-Path -LiteralPath $AntigravitySkillDir)) {
        New-Item -ItemType Directory -Path $AntigravitySkillDir -Force | Out-Null
    }
    Copy-Item -LiteralPath $SourceSkill -Destination (Join-Path $AntigravitySkillDir "SKILL.md") -Force
    Write-Host "已同步安装 Antigravity 技能: $(Join-Path $AntigravitySkillDir 'SKILL.md')"
}

if ($PrintSnippets) {
    Write-Host "`n=== 通用 JSON 配置片段（适用于 Claude Desktop / Cursor / VS Code / 其他 MCP 客户端）==="
    $Generic = [ordered]@{
        "windows-mcp" = [ordered]@{
            command = $ExePath
            args    = $ArgsList
            env     = $CleanEnv
        }
    }
    $Generic | ConvertTo-Json -Depth 10

    Write-Host "`n=== Codex config.toml 配置片段（按需手动追加到 ~/.codex/config.toml）==="
    $TomlArgs = ConvertTo-Json -InputObject $ArgsList -Compress
    Write-Host "[mcp_servers.windows-mcp]"
    Write-Host "command = $(ConvertTo-Json -InputObject $ExePath -Compress)"
    Write-Host "args = $TomlArgs"
    Write-Host ""
    Write-Host "[mcp_servers.windows-mcp.env]"
    foreach ($k in $CleanEnv.Keys) {
        Write-Host "$k = '$($CleanEnv[$k])'"
    }
}

Write-Host "`n完成！如 Antigravity 正在运行，请重启一次以加载新的配置。"
$VisionTomlPath = Join-Path $HOME ".windows-mcp\vision.toml"
if (Test-Path -LiteralPath $VisionTomlPath) {
    Write-Host "[已启用] 快视觉小脑配置：$VisionTomlPath" -ForegroundColor Green
} else {
    Write-Host "[可选加速] 如需免费快视觉定位/验收加速（支持魔搭 Qwen4-35B-A3B，不配也可正常使用），请运行根目录 Setup-Vision.cmd 或 .\custom\setup-vision.ps1。" -ForegroundColor Cyan
}
