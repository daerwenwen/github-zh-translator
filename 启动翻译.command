#!/bin/bash
cd "$(dirname "$0")" || exit 1
echo "· 正在启动 github-zh-translator ……"
echo "· 浏览器会自动打开操作页面；关掉这个窗口就停止服务。"
echo ""
python3 codezh_web.py
echo ""
echo "服务已停止，可以关闭窗口了。"
