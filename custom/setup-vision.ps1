#Requires -Version 7.0
<#
.SYNOPSIS
    10 秒配置 Windows-MCP Custom 可选“快视觉小脑”（支持免费魔搭 ModelScope 等 OpenAI 兼容视觉 API）。
.DESCRIPTION
    - 配置保存在当前用户私密目录 %USERPROFILE%\.windows-mcp\vision.toml，不写入 Git 仓库，所有 AI 客户端自动共享。
    - 完全可选：不配置也可正常使用全部桌面功能；配置后可启用零落盘 visual_click / visual_drag / visual_check 加速。
#>
param(
    [switch]$Disable,
    [switch]$SkipTest
)

$ErrorActionPreference = "Stop"
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$RepoRoot = Split-Path -Parent $PSScriptRoot
$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$UserDir = Join-Path $HOME ".windows-mcp"
$VisionToml = Join-Path $UserDir "vision.toml"

function Write-TomlString([string]$Val) {
    $escaped = $Val.Replace('\', '\\').Replace('"', '\"')
    return "`"$escaped`""
}

if ($Disable) {
    if (Test-Path -LiteralPath $VisionToml) {
        Remove-Item -LiteralPath $VisionToml -Force
        Write-Host "已关闭并移除快视觉小脑配置：$VisionToml" -ForegroundColor Yellow
    } else {
        Write-Host "当前未启用快视觉小脑配置。"
    }
    exit 0
}

Write-Host ""
Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host "  Windows-MCP Custom · 可选快视觉加速配置向导 (10 秒)" -ForegroundColor Cyan
Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host "说明：此功能完全可选，不配置也可正常使用全部桌面自动化功能。"
Write-Host "配置后保存在本机私密目录（$VisionToml），所有 AI 客户端共用，绝不入库。"
Write-Host ""

if (Test-Path -LiteralPath $VisionToml) {
    Write-Host "[当前状态] 已检测到现有配置：$VisionToml" -ForegroundColor Green
} else {
    Write-Host "[当前状态] 未配置（当前使用纯 UIA + 本地 OCR + 按需截图）" -ForegroundColor DarkGray
}

Write-Host ""
Write-Host "请选择视觉模型提供方（直接回车默认选 1）："
Write-Host "  [1] 魔搭 ModelScope（推荐·每日免费额度，国内直连，默认 Qwen/Qwen3.8-Flash-Next + Qwen4 热备）"
Write-Host "  [2] 智谱开放平台（免费 GLM-4V-Flash）"
Write-Host "  [3] 阿里云百炼 DashScope（Qwen-VL 系列）"
Write-Host "  [4] 本地 Ollama（完全离线，免 Key）"
Write-Host "  [5] 自定义 OpenAI 兼容视觉接口"
Write-Host "  [6] 仅测试当前已保存配置"
Write-Host "  [0] 关闭/清除视觉加速并退出"
Write-Host ""

$choice = (Read-Host "请输入编号 [1]").Trim()
if ([string]::IsNullOrWhiteSpace($choice)) { $choice = "1" }

if ($choice -eq "0") {
    if (Test-Path -LiteralPath $VisionToml) {
        Remove-Item -LiteralPath $VisionToml -Force
        Write-Host "已移除配置，已恢复默认纯本地模式。" -ForegroundColor Yellow
    } else {
        Write-Host "已取消，未做任何修改。"
    }
    exit 0
}

function Invoke-VisionConnectivityTest {
    if ($SkipTest) { return }
    if (-not (Test-Path -LiteralPath $VenvPython)) {
        Write-Host "[提示] 尚未运行 Install.cmd 创建 .venv，跳过连通性测试；完成安装后即自动生效。" -ForegroundColor Yellow
        return
    }
    Write-Host ""
    Write-Host "正在发送一张 64x64 极小测试图验证多模态识图连通性..." -ForegroundColor Cyan
    $code = @'
import json
from windows_mcp.desktop import vision_cerebellum as vc
res = vc.test_connection()
print(json.dumps(res, ensure_ascii=False))
'@
    try {
        $raw = & $VenvPython -c $code 2>&1
        if ($LASTEXITCODE -eq 0) {
            $parsed = ($raw | Out-String).Trim() | ConvertFrom-Json
            Write-Host "✅ 连通成功！耗时 $($parsed.elapsed)s，模型回复：$($parsed.reply)" -ForegroundColor Green
        } else {
            Write-Host "⚠️ 连通性测试未通过：" -ForegroundColor Yellow
            Write-Host ($raw | Out-String).Trim() -ForegroundColor Red
            Write-Host "常见原因：Token 填错、未在魔搭绑定阿里云账号，或模型名不可用。" -ForegroundColor Yellow
        }
    } catch {
        Write-Host "⚠️ 测试执行异常：$($_.Exception.Message)" -ForegroundColor Yellow
    }
}

if ($choice -eq "6") {
    Invoke-VisionConnectivityTest
    exit 0
}

$baseUrl = ""
$defaultModel = ""
$fallbackModels = @()
$apiKey = ""
$hintUrl = ""

switch ($choice) {
    "1" {
        $baseUrl = "https://api-inference.modelscope.cn/v1/"
        $defaultModel = "Qwen/Qwen3.8-Flash-Next"
        $fallbackModels = @("Qwen/Qwen4-35B-A3B")
        $hintUrl = "https://www.modelscope.cn/my/myaccesstoken"
        Write-Host ""
        Write-Host "魔搭免费访问令牌获取页：$hintUrl" -ForegroundColor Cyan
        Write-Host "（需登录、完成邮箱验证并绑定阿里云账号；已自动配置 Qwen/Qwen4-35B-A3B 为热备模型）" -ForegroundColor DarkGray
    }
    "2" {
        $baseUrl = "https://open.bigmodel.cn/api/paas/v4/"
        $defaultModel = "glm-4v-flash"
        $hintUrl = "https://open.bigmodel.cn/usercenter/apikeys"
        Write-Host ""
        Write-Host "智谱 API Key 获取页：$hintUrl" -ForegroundColor Cyan
    }
    "3" {
        $baseUrl = "https://dashscope.aliyuncs.com/compatible-mode/v1/"
        $defaultModel = "qwen-vl-max-latest"
        $hintUrl = "https://bailian.console.aliyun.com/"
        Write-Host ""
        Write-Host "阿里云百炼控制台：$hintUrl" -ForegroundColor Cyan
    }
    "4" {
        $baseUrl = "http://127.0.0.1:11434/v1/"
        $defaultModel = "qwen2.5vl:7b"
        $apiKey = "ollama"
        Write-Host ""
        Write-Host "本地 Ollama 默认地址：$baseUrl（请确保已拉取支持看图的视觉模型）" -ForegroundColor Cyan
    }
    "5" {
        $baseUrl = (Read-Host "请输入 OpenAI 兼容 Base URL（例如 https://xxx/v1/）").Trim()
        if ([string]::IsNullOrWhiteSpace($baseUrl)) { throw "Base URL 不能为空。" }
        $defaultModel = ""
    }
    default {
        throw "无效选项：$choice"
    }
}

if ($choice -ne "4") {
    $inputUrl = (Read-Host "接口地址 [$baseUrl]（直接回车使用默认）").Trim()
    if (-not [string]::IsNullOrWhiteSpace($inputUrl)) { $baseUrl = $inputUrl }
}

if ([string]::IsNullOrWhiteSpace($defaultModel)) {
    $model = (Read-Host "请输入视觉模型 ID").Trim()
} else {
    $inputModel = (Read-Host "视觉模型 ID [$defaultModel]（直接回车使用默认）").Trim()
    $model = if ([string]::IsNullOrWhiteSpace($inputModel)) { $defaultModel } else { $inputModel }
}
if ([string]::IsNullOrWhiteSpace($model)) { throw "模型 ID 不能为空。" }

if ($choice -ne "4") {
    $apiKey = (Read-Host "请粘贴 API Key / Access Token").Trim()
    if ([string]::IsNullOrWhiteSpace($apiKey)) { throw "API Key 不能为空。" }
}

if (-not (Test-Path -LiteralPath $UserDir)) {
    New-Item -ItemType Directory -Path $UserDir -Force | Out-Null
}

$fbLine = ""
if ($fallbackModels.Count -gt 0) {
    $fbJoined = ($fallbackModels | ForEach-Object { Write-TomlString $_ }) -join ", "
    $fbLine = "`nfallback_models = [$fbJoined]"
}

$tomlContent = @"
# Windows-MCP Custom 本机快视觉小脑配置（仅存于当前用户目录，切勿分享或提交到 Git）
# 环境变量 WINDOWS_MCP_VISION_* 优先级高于此文件。

[vision]
enabled = true
base_url = $(Write-TomlString $baseUrl)
api_key = $(Write-TomlString $apiKey)
model = $(Write-TomlString $model)$fbLine
timeout = 15.0
"@

$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($VisionToml, $tomlContent + "`n", $Utf8NoBom)
Write-Host ""
Write-Host "已保存至：$VisionToml" -ForegroundColor Green

Invoke-VisionConnectivityTest

Write-Host ""
Write-Host "配置完成！无需修改各 AI 客户端的 JSON，重载一次 windows-mcp 即可启用 visual_click / visual_drag / visual_check。" -ForegroundColor Green
