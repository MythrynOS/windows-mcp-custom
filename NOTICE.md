# 来源与改动 / Attribution

Windows-MCP Custom 1.2.2 is an independently maintained derivative by [MythrynOS](https://github.com/MythrynOS).

- Original project: [CursorTouch/Windows-MCP](https://github.com/CursorTouch/Windows-MCP)
- Original author: Jeomon George and upstream contributors
- Original copyright: Copyright (c) 2025 JEOMON GEORGE
- Source baseline: [b4733e65edf49b401cb3dd507e6a8ef1daa4284d](https://github.com/CursorTouch/Windows-MCP/tree/b4733e65edf49b401cb3dd507e6a8ef1daa4284d), upstream package version 0.9.1
- License: [MIT](LICENSE.md). This distribution retains the full original license and copyright notice.

定制版增加了 WindowState、Batch、UIA 与本机 OCR 文字定位、步骤配方、局部截图、急停检查、窗口权限提示和多客户端配置导出。定制版的版本号与上游 Python 包独立。上游作者不负责维护或支持本发行版。

This edition adds window inspection, batched actions, text targeting, local recipes, screenshot sizing, input guards and client configuration export. The upstream project does not maintain this distribution. The installer uses [gsudo](https://github.com/gerardog/gsudo) by Gerardo Grignoli for the default administrator profile. It downloads the official portable release if needed. The utility and Python dependencies are distributed separately.
