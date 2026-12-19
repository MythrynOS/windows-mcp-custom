#Requires -Version 5.1
<#
.SYNOPSIS
    一键同步 CursorTouch/Windows-MCP 上游更新，并自动将 custom 分支平铺到最新版本之上。
.DESCRIPTION
    1. 保持 main 分支与 upstream/main 100% 一致（纯快进）。
    2. 将 custom 分支 rebase 到最新 main（因为你的优化集中在 custom/ 目录，通常零冲突）。
    3. 同步依赖（uv sync --frozen --no-dev）。
    4. 可选传 -Push 自动同步到你的私有 GitHub 仓库。
.EXAMPLE
    .\custom\sync-upstream.ps1
    .\custom\sync-upstream.ps1 -Push
#>
param(
    [switch]$Push,
    [switch]$SkipSyncEnv
)

$ErrorActionPreference = "Stop"
$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

$RepoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $RepoRoot
try {
    # 检查工作区是否干净，防止误操作覆盖未提交修改
    $Dirty = git status --porcelain
    if ($Dirty) {
        throw "工作区有未提交的改动，请先 commit 或 stash 后再同步上游。`n$Dirty"
    }

    $OrigBranch = (git branch --show-current).Trim()
    if (-not $OrigBranch) {
        throw "当前处于 detached HEAD 状态，请先切回 custom 分支。"
    }

    Write-Host "=== 1. 拉取上游更新 (upstream) ==="
    git fetch upstream --tags
    if ($LASTEXITCODE -ne 0) { throw "git fetch upstream 失败" }

    Write-Host "=== 2. 快进更新 main 分支与上游一致 ==="
    git checkout main
    if ($LASTEXITCODE -ne 0) { throw "切到 main 失败" }
    git merge --ff-only upstream/main
    if ($LASTEXITCODE -ne 0) { throw "main 无法快进合并，请检查是否误改过 main 分支" }

    Write-Host "=== 3. 将 custom 分支 rebase 到最新 main ==="
    git checkout custom
    if ($LASTEXITCODE -ne 0) { throw "切到 custom 失败" }
    git rebase main
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "检测到少数代码冲突！请解决冲突后执行 git rebase --continue，或执行 git rebase --abort 取消本次同步。"
        exit 2
    }

    if (-not $SkipSyncEnv) {
        Write-Host "=== 4. 更新本地依赖环境 ==="
        uv sync --frozen --no-dev
        if ($LASTEXITCODE -ne 0) { throw "uv sync 失败" }
    }

    if ($Push) {
        Write-Host "=== 5. 推送到私有仓库 (origin) ==="
        git push origin main
        if ($LASTEXITCODE -ne 0) { throw "推送 main 失败" }
        git push --force-with-lease origin custom
        if ($LASTEXITCODE -ne 0) { throw "推送 custom 失败" }
    } else {
        Write-Host "`n已本地同步完成！确认没问题后可手动推送到私有库："
        Write-Host "  git push origin main"
        Write-Host "  git push --force-with-lease origin custom"
    }

    Write-Host "`n同步成功！如正在运行 Antigravity，请重启一次加载新版 windows-mcp。"
} finally {
    Pop-Location
}
