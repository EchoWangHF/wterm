#!/bin/sh
# Build an architecture-independent package without root privileges.
set -eu
umask 022
source_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
version=${1:-$(cat "$source_dir/VERSION")}
dpkg --validate-version "$version"
case "$version" in
    *[!0-9A-Za-z.+:~\-]*) echo 'Invalid package version' >&2; exit 1 ;;
esac
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT HUP INT TERM
chmod 755 "$stage"
app_dir="$stage/usr/share/ztermpy"
doc_dir="$stage/usr/share/doc/ztermpy"
install -d "$stage/DEBIAN" "$stage/usr/bin" "$app_dir" "$doc_dir" \
    "$stage/usr/share/applications" "$stage/usr/share/icons/hicolor/scalable/apps"
install -m 644 "$source_dir/app.py" "$source_dir/model.py" "$source_dir/preferences.py" "$source_dir/quota.py" \
    "$source_dir/file_browser.py" "$source_dir/transfer.py" "$source_dir/diagnostics.py" "$source_dir/background.py" \
    "$source_dir/workbench.svg" "$app_dir/"
install -m 755 "$source_dir/credentials.py" "$app_dir/"
printf '%s\n' "$version" > "$app_dir/VERSION"
install -d "$app_dir/backgrounds" "$app_dir/icons/hicolor/scalable/actions"
install -m 644 "$source_dir/backgrounds/zterm-mist-light.png" \
    "$source_dir/backgrounds/zterm-mist-dark.png" "$source_dir/backgrounds/generation-prompts.json" \
    "$app_dir/backgrounds/"
install -m 644 "$source_dir/icons/hicolor/scalable/actions/"*.svg \
    "$app_dir/icons/hicolor/scalable/actions/"
install -m 644 "$source_dir/README.md" "$source_dir/CHANGELOG.md" "$source_dir/HELP.txt" "$source_dir/THEME_SOURCES.txt" \
    "$source_dir/LICENSE" "$source_dir/THIRD_PARTY_NOTICES.txt" "$doc_dir/"
cat "$source_dir/THIRD_PARTY_NOTICES.txt" "$source_dir/LICENSE" > "$doc_dir/copyright"
install -m 644 "$source_dir/workbench.svg" \
    "$stage/usr/share/icons/hicolor/scalable/apps/local.ztermpy.App.svg"
cat > "$stage/usr/bin/ztermpy" <<'LAUNCHER'
#!/bin/sh
exec /usr/bin/python3 /usr/share/ztermpy/app.py "$@"
LAUNCHER
chmod 755 "$stage/usr/bin/ztermpy"
cat > "$stage/usr/share/applications/local.ztermpy.App.desktop" <<'DESKTOP'
[Desktop Entry]
Type=Application
Name=zTermPy
Name[zh_CN]=zTermPy
Comment=SSH servers and per-server terminal sessions (Legacy Python/GTK3)
Exec=/usr/bin/ztermpy
Icon=local.ztermpy.App
Terminal=false
Categories=System;TerminalEmulator;Network;
StartupNotify=true
StartupWMClass=ztermpy
DESKTOP
cat > "$stage/DEBIAN/control" <<CONTROL
Package: ztermpy
Version: $version
Section: utils
Priority: optional
Architecture: all
Maintainer: zhouyawei <185499624@qq.com>
Depends: python3 (>= 3.9), python3-gi, python3-gi-cairo, python3-cairo, python3-pil, python3-paramiko, gir1.2-gtk-3.0, gir1.2-vte-2.91, gir1.2-secret-1, librsvg2-common, openssh-client
Recommends: gnome-keyring
Homepage: https://github.com/zhou411X/ztermpy
Description: zTermPy terminal with grouped SSH sessions (Legacy Python/GTK3)
 Independent local and SSH terminal with a collapsible server sidebar,
 per-server session tabs, SFTP file transfers, diagnostic logs,
 configurable fonts, 42 named color themes, unified symbolic icons and image backgrounds.
CONTROL
# dpkg records root ownership; the staging directory remains user-owned.
install -d "$source_dir/dist"
artifact="ztermpy_${version}_all.deb"
dpkg-deb --root-owner-group --build "$stage" "$source_dir/dist/$artifact"
(cd "$source_dir/dist" && sha256sum "$artifact" > SHA256SUMS)
printf 'Built: %s/dist/%s\n' "$source_dir" "$artifact"
