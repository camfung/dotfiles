#!/bin/bash
set -e

if command -v zed &>/dev/null || [ -x ~/.local/bin/zed ]; then
  echo "zed already installed: $(command -v zed || echo ~/.local/bin/zed)"
  exit 0
fi

# Official installer — unpacks into ~/.local/zed.app and links ~/.local/bin/zed
# (no sudo). Linux and macOS. https://zed.dev/docs/linux
if command -v curl &>/dev/null; then
  curl -fsSL https://zed.dev/install.sh | sh
elif command -v wget &>/dev/null; then
  wget -qO- https://zed.dev/install.sh | sh
else
  echo "Need curl or wget to install zed"
  exit 1
fi

echo "zed installed: ~/.local/bin/zed"
