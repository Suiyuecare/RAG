#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
echo "僅盤點舊檔。請由權責部門在 ERP 引用依據、編纂並送審。"
python3 -B load_library.py
