#Requires -Version 7.0
# Resolve a signed helper at configuration time. Never run it during setup.
param([string]$GsudoPath)
$ErrorActionPreference = 'Stop'

function Confirm-McpHelper([string]$Path, [string]$Hash) {
    $file = Get-Item -LiteralPath $Path -ErrorAction Stop
    if ($file.PSIsContainer -or $file.Name -ne 'gsudo.exe' -or $file.FullName.StartsWith('\\') -or
        ($file.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw '请选择可信的本机 gsudo.exe 文件。'
    }
    if ($Hash -and (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash -ne $Hash) {
        throw 'gsudo.exe SHA-256 校验失败。'
    }
    $signature = Get-AuthenticodeSignature -LiteralPath $file.FullName
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch '^CN=Gerardo Grignoli,') {
        throw 'gsudo 数字签名无效或发布者不匹配。'
    }
    return $file.FullName
}

if ($GsudoPath) { return Confirm-McpHelper $GsudoPath }
$installed = Get-Command gsudo.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
if ($installed) { return Confirm-McpHelper $installed.Source }

$arch = [Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString().ToLowerInvariant()
$hashes = @{
    x86   = '630f7b1097516fa533e483e9a1141f9fb6ec6b7c8c65bbf5c61e7348aeb4b764'
    x64   = '80429dbaf959263030c87fc610c2f1052b08c63575e1dad56cac5e502eecb414'
    arm64 = 'ce3c046b52a8a9c244bb4a7c9714c51aad8cf98e9c638c35e9b4a2a8fc874833'
}
if (-not $hashes.ContainsKey($arch)) { throw "不支持的系统架构 $arch" }
$cache = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) "Windows-MCP-Custom\gsudo\2.6.1\$arch"
$target = Join-Path $cache 'gsudo.exe'
if (-not (Test-Path -LiteralPath $target)) {
    Write-Host '正在下载 gsudo 2.6.1 便携版。仅保存已校验的本机辅助程序。'
    $null = [IO.Directory]::CreateDirectory($cache)
    $stage = Join-Path $cache ([guid]::NewGuid().ToString('N'))
    $null = New-Item -ItemType Directory -Path $stage
    $zip = Join-Path $stage 'portable.zip'
    $binary = Join-Path $stage 'gsudo.exe'
    try {
        Invoke-WebRequest -Uri 'https://github.com/gerardog/gsudo/releases/download/v2.6.1/gsudo.portable.zip' -OutFile $zip -TimeoutSec 90
        if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne '21130bf178d7b9891207f00bff56f05b6b363ce9cec7b2d084e45fb12ee51f44') {
            throw 'gsudo ZIP SHA-256 校验失败。'
        }
        $archive = [IO.Compression.ZipFile]::OpenRead($zip)
        try {
            [IO.Compression.ZipFileExtensions]::ExtractToFile($archive.GetEntry("$arch/gsudo.exe"), $binary)
        } finally { $archive.Dispose() }
        $null = Confirm-McpHelper $binary $hashes[$arch]
        [IO.File]::Move($binary, $target)
    } finally {
        foreach ($item in @($binary, $zip)) {
            if (Test-Path -LiteralPath $item) { Remove-Item -LiteralPath $item }
        }
        [IO.Directory]::Delete($stage)
    }
}
return Confirm-McpHelper $target $hashes[$arch]
