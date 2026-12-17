#!/usr/bin/env bash
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
STATE="${XDG_DATA_HOME:-$HOME/.local/share}/inari-ru"
VPY="$STATE/venv/bin/python"

if ! command -v python3 >/dev/null 2>&1; then
    echo "Не найден python3. Установите Python 3.10 или новее" >&2
    exit 1
fi
if [ ! -x "$VPY" ]; then
    mkdir -p "$STATE"
    python3 -m venv "$STATE/venv" || {
        echo "Не удалось создать venv. Установите пакет python3-venv" >&2
        exit 1
    }
fi
if ! "$VPY" -c 'import UnityPy, PIL; from importlib.metadata import version; assert version("UnityPy") == "1.25.4"; assert hasattr(PIL.Image, "Resampling")' >/dev/null 2>&1; then
    echo "Установка зависимостей (UnityPy 1.25.4, Pillow)..."
    "$VPY" -m pip install --quiet --disable-pip-version-check 'UnityPy==1.25.4' 'Pillow>=10.0'
fi

if [ -f "$HERE/resources/manifest.json" ]; then
    exec "$VPY" "$HERE/inari_ru_install.py" --resources "$HERE/resources" "$@"
else
    exec "$VPY" "$HERE/inari_ru_install.py" "$@"
fi
