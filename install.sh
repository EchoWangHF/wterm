#!/bin/sh
set -eu
source_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
data_dir="${XDG_DATA_HOME:-$HOME/.local/share}"
app_dir="$data_dir/wterm"
bin_dir="$HOME/.local/bin"
icon_dir="$data_dir/icons/hicolor"
install -d "$app_dir" "$data_dir/applications" "$bin_dir" "$icon_dir/scalable/apps"
install -m 644 "$source_dir/app.py" "$source_dir/model.py" "$source_dir/preferences.py" \
    "$source_dir/file_browser.py" "$source_dir/transfer.py" "$source_dir/diagnostics.py" "$source_dir/background.py" \
    "$source_dir/README.md" "$source_dir/CHANGELOG.md" \
    "$source_dir/HELP.txt" "$source_dir/THEME_SOURCES.txt" "$source_dir/workbench.svg" \
    "$source_dir/LICENSE" "$source_dir/THIRD_PARTY_NOTICES.txt" "$source_dir/VERSION" "$app_dir/"
install -m 644 "$source_dir/workbench.svg" "$icon_dir/scalable/apps/local.wterm.App.svg"
install -m 755 "$source_dir/credentials.py" "$app_dir/"
install -d "$app_dir/backgrounds" "$app_dir/icons/hicolor/scalable/actions"
install -m 644 "$source_dir/backgrounds/wterm-mist-light.png" \
    "$source_dir/backgrounds/wterm-mist-dark.png" "$source_dir/backgrounds/generation-prompts.json" \
    "$app_dir/backgrounds/"
install -m 644 "$source_dir/icons/hicolor/scalable/actions/"*.svg \
    "$app_dir/icons/hicolor/scalable/actions/"
# The launcher resolves XDG_DATA_HOME at runtime, including paths with spaces.
cat > "$bin_dir/wterm" <<'LAUNCHER'
#!/bin/sh
exec /usr/bin/python3 "${XDG_DATA_HOME:-$HOME/.local/share}/wterm/app.py" "$@"
LAUNCHER
chmod 755 "$bin_dir/wterm"
cat > "$data_dir/applications/local.wterm.App.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=wTerm
Name[zh_CN]=wTerm
Comment=Local terminals, grouped SSH sessions and SFTP transfers
Comment[zh_CN]=本地终端、分组 SSH 会话和 SFTP 文件传输
Exec="$bin_dir/wterm"
Icon=local.wterm.App
Terminal=false
Categories=System;TerminalEmulator;
StartupNotify=true
StartupWMClass=wterm
DESKTOP
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -f -t "$icon_dir"
fi
printf 'Installed: %s\n' "$bin_dir/wterm"
