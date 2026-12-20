#Requires -Version 5.1
<#
.SYNOPSIS
    为本机的 stdio 客户端导出独立配置片段，不修改任何客户端。
.EXAMPLE
    .\custom\export-clients.ps1 -OutputDir .\local-standard
    .\custom\export-clients.ps1 -OutputDir .\local-admin -AdminDesktop -GsudoPath 'C:\Tools\gsudo.exe'
#>
param(
    [Parameter(Mandatory=$true)][string]$OutputDir,
    [switch]$AdminDesktop,
    [string]$GsudoPath
)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$server = (Get-Item -LiteralPath (Join-Path $repo '.venv\Scripts\windows-mcp.exe') -ErrorAction Stop).FullName
if ($GsudoPath -and -not $AdminDesktop) { throw '指定 GsudoPath 需要同时明确选择 -AdminDesktop。' }
$dest = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDir)
if (Test-Path -LiteralPath $dest) { throw "请使用新的导出目录，避免覆盖已有配置。$dest" }

# Do not serialize arbitrary local environment variables or secrets to snippets.
$allowed = @('ANONYMIZED_TELEMETRY','PYTHONUNBUFFERED','WINDOWS_MCP_DISABLE_FLASH',
    'WINDOWS_MCP_MERGE_WORD_NODES','WINDOWS_MCP_MAX_TREE_ELEMENTS',
    'WINDOWS_MCP_UIA_CONNECTION_TIMEOUT_MS','WINDOWS_MCP_UIA_TRANSACTION_TIMEOUT_MS',
    'WINDOWS_MCP_CONTROL','WINDOWS_MCP_SCREENSHOT_BACKEND')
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
$tools = @('WindowState','Batch','Snapshot','Screenshot','DisplayInventory','Click',
    'Type','Move','Scroll','Shortcut','Wait','WaitFor') | Where-Object { $_ -notin $exclude }
if (-not $tools) { throw '桌面工具已全部排除，已中止。' }
$command = $server
$arguments = @('serve','--transport','stdio','--language',$lang,'--tools',($tools -join ','))
if ($AdminDesktop) {
    if (-not $GsudoPath) {
        $GsudoPath = (Get-Command gsudo.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
    }
    if (-not $GsudoPath) { throw '管理员配置需要官方 gsudo.exe。请指定 -GsudoPath，无需安装服务。' }
    $helper = Get-Item -LiteralPath $GsudoPath -ErrorAction Stop
    if ($helper.Name -ne 'gsudo.exe' -or $helper.PSIsContainer) { throw '请选择 gsudo.exe。' }
    $signature = Get-AuthenticodeSignature -LiteralPath $helper.FullName
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch '^CN=Gerardo Grignoli,') {
        throw 'gsudo 数字签名无效或发布者不匹配。'
    }
    if ($server -match '[&|^%!<>"\r\n]' -or $server.StartsWith('\\')) { throw '请使用不含命令元字符的本地仓库路径。' }
    $command = $helper.FullName
    $arguments = @('--direct','--loglevel','Error',$server) + $arguments
    Write-Warning "此配置在连接时请求管理员权限。仅给可信的本地客户端使用。$command"
}
$entry = [ordered]@{command=$command; args=$arguments; env=$envMap}
$vscode = [ordered]@{type='stdio';command=$command;args=$arguments;env=$envMap}
function ConvertTo-McpScalar([string]$Value) {
    # JSON quoted strings are also valid TOML basic strings and YAML scalars.
    return (ConvertTo-Json -InputObject $Value -Compress)
}
$toml = @('[mcp_servers.windows-mcp]',('command = ' + (ConvertTo-McpScalar $command)),
    ('args = ' + (ConvertTo-Json -InputObject $arguments -Compress)),
    'startup_timeout_sec = 90','tool_timeout_sec = 120','','[mcp_servers.windows-mcp.env]')
foreach ($k in $envMap.Keys) { $toml += "$k = " + (ConvertTo-McpScalar $envMap[$k]) }
$yaml = @('- id: windows-mcp-bridge','  disabled: false','  config:',
    '    serverName: windows','    transport: stdio',
    ('    command: ' + (ConvertTo-McpScalar $command)),
    ('    args: ' + (ConvertTo-Json -InputObject $arguments -Compress)),
    '    toolCallTimeoutMs: 120000','    failOnStartupError: false',
    '    reconnect: { enabled: false }',('    env: ' + (ConvertTo-Json -InputObject $envMap -Compress)))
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
