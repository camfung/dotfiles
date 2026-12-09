#!/bin/bash
set -e

# Neovim — official release tarball into /opt (env.zsh already has
# /opt/nvim-linux-x86_64/bin on PATH). Distro packages lag behind and the
# config in ~/.config/nvim targets recent stable. Override with NVIM_PREFIX.
NVIM_PREFIX="${NVIM_PREFIX:-/opt}"

case "$(uname -s)-$(uname -m)" in
  Linux-x86_64) asset=nvim-linux-x86_64 ;;
  Linux-aarch64|Linux-arm64) asset=nvim-linux-arm64 ;;
  Darwin-*) asset="" ;;
  *) echo "No nvim build for $(uname -s)-$(uname -m)"; exit 1 ;;
esac

if command -v nvim &>/dev/null || [ -x ~/.local/bin/nvim ] \
   || { [ -n "$asset" ] && [ -x "$NVIM_PREFIX/$asset/bin/nvim" ]; }; then
  echo "nvim already installed"
elif [ -z "$asset" ]; then
  if command -v brew &>/dev/null; then
    brew install neovim
  else
    echo "Install Homebrew, then: brew install neovim"
    exit 1
  fi
else
  url="https://github.com/neovim/neovim/releases/latest/download/$asset.tar.gz"
  tmp="$(mktemp -d)"
  trap 'rm -rf "$tmp"' EXIT

  echo "Downloading $url"
  if command -v curl &>/dev/null; then
    curl -fL --progress-bar "$url" -o "$tmp/nvim.tar.gz"
  elif command -v wget &>/dev/null; then
    wget -q --show-progress "$url" -O "$tmp/nvim.tar.gz"
  else
    echo "Need curl or wget to install nvim"
    exit 1
  fi

  # Tarball's top-level dir is nvim-linux-<arch>/
  tar -xzf "$tmp/nvim.tar.gz" -C "$tmp"

  SUDO=""
  [ -w "$NVIM_PREFIX" ] || SUDO="sudo"
  $SUDO mkdir -p "$NVIM_PREFIX"
  $SUDO rm -rf "${NVIM_PREFIX:?}/$asset"
  $SUDO mv "$tmp/$asset" "$NVIM_PREFIX/$asset"

  # Symlink so arm64 (not covered by the x86_64 PATH entry in env.zsh) works too.
  # nvim resolves its runtime dir through the symlink.
  mkdir -p ~/.local/bin
  ln -sf "$NVIM_PREFIX/$asset/bin/nvim" ~/.local/bin/nvim

  echo "nvim installed: $NVIM_PREFIX/$asset (linked ~/.local/bin/nvim)"
fi

# The nvim config (kickstart-based) needs a C compiler to build treesitter
# parsers, make for telescope-fzf-native, and unzip for Mason. git and rg are
# installed elsewhere. macOS gets these from Xcode CLT.
if [ "$(uname -s)" = "Linux" ]; then
  missing=()
  for cmd in gcc make unzip; do
    command -v "$cmd" &>/dev/null || missing+=("$cmd")
  done
  if [ ${#missing[@]} -gt 0 ]; then
    echo "Installing nvim config prerequisites: ${missing[*]}"
    if command -v apt-get &>/dev/null; then
      sudo apt-get update -qq && sudo apt-get install -y "${missing[@]}"
    elif command -v pacman &>/dev/null; then
      sudo pacman -S --noconfirm "${missing[@]}"
    elif command -v dnf &>/dev/null; then
      sudo dnf install -y "${missing[@]}"
    else
      echo "No supported package manager — install manually: ${missing[*]}"
      exit 1
    fi
  fi
fi
