#Requires -Version 7.0
<#
.SYNOPSIS
    为本机的 stdio 客户端导出独立配置片段，不修改任何客户端。
.EXAMPLE
    .\custom\export-clients.ps1 -OutputDir .\local-standard -StandardDesktop
    .\custom\export-clients.ps1 -OutputDir .\local-admin -AdminDesktop -GsudoPath 'C:\Tools\gsudo.exe'
#>
param(
    [Parameter(Mandatory=$true,ParameterSetName='Files')][string]$OutputDir,
    [Parameter(Mandatory=$true,ParameterSetName='Entry')][switch]$AsEntry,
    [switch]$AdminDesktop,
    [switch]$StandardDesktop,
    [string]$GsudoPath
)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$server = (Get-Item -LiteralPath (Join-Path $repo '.venv\Scripts\windows-mcp.exe') -ErrorAction Stop).FullName
if ($StandardDesktop -and ($AdminDesktop -or $GsudoPath)) { throw '普通模式不能与管理员配置同时使用。' }
if (-not $AsEntry) {
    $dest = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDir)
    if (Test-Path -LiteralPath $dest) { throw "请使用新的导出目录，避免覆盖已有配置。$dest" }
}

# Do not serialize arbitrary local environment variables or secrets to snippets.
$allowed = @('ANONYMIZED_TELEMETRY','PYTHONUNBUFFERED','WINDOWS_MCP_DISABLE_FLASH',
    'WINDOWS_MCP_MERGE_WORD_NODES','WINDOWS_MCP_MAX_TREE_ELEMENTS',
    'WINDOWS_MCP_UIA_CONNECTION_TIMEOUT_MS','WINDOWS_MCP_UIA_TRANSACTION_TIMEOUT_MS',
    'WINDOWS_MCP_CONTROL','WINDOWS_MCP_COOPERATIVE','WINDOWS_MCP_CONTROL_IDLE_TIMEOUT',
    'WINDOWS_MCP_CONTROL_IDLE_RELEASE','WINDOWS_MCP_AUTO_RESUME','WINDOWS_MCP_AUTO_RESUME_WAIT',
    'WINDOWS_MCP_SCREENSHOT_BACKEND',
    'WINDOWS_MCP_VISION_BASE_URL','WINDOWS_MCP_VISION_MODEL','WINDOWS_MCP_VISION_TIMEOUT')
$envMap = [ordered]@{}
$exclude = @()
$lang = 'zh-CN'
foreach ($name in @('settings.json','settings.local.json')) {
    $file = Join-Path $PSScriptRoot $name
    if (-not (Test-Path -LiteralPath $file)) { continue }
    $settings = Get-Content -LiteralPath $file -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($settings.language) { $lang = [string]$settings.language }
    $exclude += @($settings.excludeTools)
    foreach ($key in $allowed) {
        $value = [string]$settings.env.$key
        if (-not [string]::IsNullOrWhiteSpace($value)) { $envMap[$key] = $value }
    }
}
if ($lang -notmatch '^[A-Za-z0-9_-]+$') { throw 'Invalid language identifier' }
# 默认桌面模式只暴露 6 个核心精锐工具（ControlStatus 由服务自动保留），避免弱模型退化为反复单步 Click/Type/Snapshot
$tools = @('Batch','WindowState','Screenshot','Clipboard','DisplayInventory') | Where-Object { $_ -notin $exclude }
if (-not $tools) { throw '桌面工具已全部排除，已中止。' }
$command = $server
$arguments = @('serve','--transport','stdio','--language',$lang,'--tools',($tools -join ','))
if (-not $StandardDesktop) {
    $helperPath = & (Join-Path $PSScriptRoot 'resolve-gsudo.ps1') -GsudoPath $GsudoPath
    if ($server -match '[&|^%!<>"\r\n]' -or $server.StartsWith('\\')) { throw '请使用不含命令元字符的本地仓库路径。' }
    $command = $helperPath
    $arguments = @('--direct','--loglevel','Error',$server) + $arguments
    Write-Warning "此配置在连接时请求管理员权限。仅给可信的本地客户端使用。$command"
}
$entry = [ordered]@{command=$command; args=$arguments; env=$envMap}
if ($AsEntry) { return $entry }
$vscode = [ordered]@{type='stdio';command=$command;args=$arguments;env=$envMap}
function ConvertTo-McpScalar([string]$Value) {
    # JSON quoted strings are also valid TOML basic strings and YAML scalars.
    return (ConvertTo-Json -InputObject $Value -Compress)
}
$toml = @('[mcp_servers.windows-mcp]',('command = ' + (ConvertTo-McpScalar $command)),
    ('args = ' + (ConvertTo-Json -InputObject $arguments -Compress)),
    'startup_timeout_sec = 90','tool_timeout_sec = 120','','[mcp_servers.windows-mcp.env]')
foreach ($k in $envMap.Keys) { $toml += "$k = " + (ConvertTo-McpScalar $envMap[$k]) }
# DSH may launch a worker without a usable default temp directory.
$dshEnv = [ordered]@{}
foreach ($key in $envMap.Keys) { $dshEnv[$key] = $envMap[$key] }
$dshEnv['PYTHONUTF8'] = '1'
if ($StandardDesktop) {
    $tmp = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'Windows-MCP-Custom\dsh-temp'
    $null = [IO.Directory]::CreateDirectory($tmp)
    foreach ($key in @('TMP','TEMP','TMPDIR')) { $dshEnv[$key] = $tmp }
}
$yaml = @('- id: windows-mcp-bridge','  disabled: false','  config:',
    '    serverName: windows','    transport: stdio',
    ('    command: ' + (ConvertTo-McpScalar $command)),
    ('    args: ' + (ConvertTo-Json -InputObject $arguments -Compress)),
    ('    cwd: ' + (ConvertTo-McpScalar $repo)),
    '    startupTimeoutMs: 90000','    toolCallTimeoutMs: 120000','    failOnStartupError: false',
    '    reconnect: { enabled: false }',('    env: ' + (ConvertTo-Json -InputObject $dshEnv -Compress)))
$files = [ordered]@{
    'mcp.json' = (ConvertTo-Json -InputObject @{mcpServers=@{'windows-mcp'=$entry}} -Depth 8)
    'vscode.mcp.json' = (ConvertTo-Json -InputObject @{servers=@{'windows-mcp'=$vscode}} -Depth 8)
    'codex.toml' = ($toml -join [Environment]::NewLine)
    'dsh.cordis.patch.yml' = ($yaml -join [Environment]::NewLine)
}
$null = New-Item -ItemType Directory -Path $dest -ErrorAction Stop
foreach ($key in $files.Keys) {
    $bytes = [Text.Encoding]::UTF8.GetBytes($files[$key] + [Environment]::NewLine)
    $stream = [IO.File]::Open((Join-Path $dest $key),[IO.FileMode]::CreateNew)
    try { $stream.Write($bytes,0,$bytes.Length) } finally { $stream.Dispose() }
}
Write-Host "已导出 4 份本机片段。请仅合并所需的条目，保留原有配置。$dest"
