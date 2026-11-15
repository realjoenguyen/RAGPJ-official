"""Boot-time desktop configuration helpers for DesktopEnv."""

from __future__ import annotations

import json
import logging
import os
import shlex
import time

import requests


logger = logging.getLogger("desktopenv.env")

GIMP_CACHE_WARM_MARKER_REL = ".cache/osworld/gimp_first_run_warmed"


def _env_flag_enabled(name: str, default: str = "1") -> bool:
    return os.getenv(name, default).strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _positive_float_env(name: str, default: float) -> float:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        logger.warning("%s=%r is invalid; using %.1fs", name, value, default)
        return default
    if parsed <= 0:
        logger.warning("%s=%r must be > 0; using %.1fs", name, value, default)
        return default
    return parsed


def _format_shell_duration(seconds: float) -> str:
    if seconds.is_integer():
        return str(int(seconds))
    return f"{seconds:.3f}".rstrip("0").rstrip(".")


def configure_vm_desktop(self) -> None:
    """Apply boot-time desktop tweaks for shortcut + STATE1 determinism."""
    url = f"http://{self.vm_ip}:{self.server_port}/execute"
    # dconf reset -f /path/ recursively resets all keys under that path
    # to their GSettings schema defaults.
    schemas = [
        "/org/gnome/settings-daemon/plugins/media-keys/",
        "/org/gnome/desktop/wm/keybindings/",
        "/org/gnome/shell/keybindings/",
        "/org/gnome/mutter/keybindings/",
    ]
    reset_cmd = " ; ".join(f"dconf reset -f {s}" for s in schemas)
    center_cmd = "gsettings set org.gnome.mutter center-new-windows true"
    # Re-assert the Ctrl+Alt+T -> gnome-terminal binding. On Ubuntu this is
    # set via a Debian/Ubuntu dconf *profile* override, not the upstream
    # GNOME schema default, so the dconf reset above drops it.
    terminal_cmd = (
        "gsettings set org.gnome.settings-daemon.plugins.media-keys "
        "terminal \"['<Primary><Alt>t']\" 2>/dev/null || true"
    )
    # Force VLC as default video handler. Base image defaults to GNOME Videos
    # (Totem), so `open /path/to/video.mp4` launches Totem and breaks tasks
    # that activate a VLC window by title.
    mime_cmd = (
        "xdg-mime default vlc.desktop "
        "video/mp4 video/x-msvideo video/x-matroska video/webm "
        "video/quicktime video/mpeg video/ogg video/3gpp video/x-flv "
        "2>/dev/null || true"
    )
    # Hide non-deterministic desktop banners. Ubuntu can queue the software
    # update banner before this hook runs, so the per-application settings alone
    # do not prevent that already-queued banner from appearing later. Disable
    # banners globally and dismiss any banner which is already on screen. Tasks
    # which exercise notifications explicitly set show-banners in task setup.
    update_notification_cmd = (
        "gsettings set org.gnome.desktop.notifications show-banners false "
        "2>/dev/null || true; "
        "gsettings set org.gnome.desktop.notifications.application:"
        "/org/gnome/desktop/notifications/application/"
        "snap-store-ubuntu-software-local-file/ "
        "show-banners false 2>/dev/null || true; "
        "gsettings set org.gnome.desktop.notifications.application:"
        "/org/gnome/desktop/notifications/application/update-manager/ "
        "show-banners false 2>/dev/null || true; "
        "xdotool key Escape 2>/dev/null || true"
    )
    cmd = (
        f"{reset_cmd} ; {center_cmd} ; {terminal_cmd} ; {mime_cmd} ; "
        f"{update_notification_cmd}"
    )
    try:
        r = requests.post(url, json={"command": cmd, "shell": True}, timeout=30)
        if r.status_code == 200:
            logger.info(
                "Reset GNOME keyboard shortcuts and enabled center-new-windows on VM"
            )
        else:
            logger.warning(
                "Failed to configure GNOME desktop: status %d",
                r.status_code,
            )
    except Exception as e:
        logger.warning("Failed to configure GNOME desktop: %s", e)

    # Disable VS Code's timed startup UI. Without this, `code <folder>` can
    # asynchronously render the Welcome tab, an application-update toast, or
    # a language-extension recommendation after the initial observation.
    if os.getenv("OSWORLD_VSCODE_DETERMINISTIC", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    ):
        vscode_cfg_cmd = (
            "mkdir -p ~/.config/Code/User && "
            "python3 - <<'PYEOF'\n"
            "import json, pathlib\n"
            "p = pathlib.Path.home() / '.config/Code/User/settings.json'\n"
            "keybindings = pathlib.Path.home() / '.config/Code/User/keybindings.json'\n"
            "try:\n"
            "    cfg = json.loads(p.read_text()) if p.exists() else {}\n"
            "except Exception:\n"
            "    cfg = {}\n"
            "cfg['workbench.startupEditor'] = 'none'\n"
            "cfg['update.mode'] = 'none'\n"
            "cfg['extensions.ignoreRecommendations'] = True\n"
            "p.write_text(json.dumps(cfg, indent=2))\n"
            "if not keybindings.exists():\n"
            "    keybindings.write_text('[]\\n')\n"
            "PYEOF\n"
        )
        try:
            r = requests.post(
                url,
                json={"command": vscode_cfg_cmd, "shell": True},
                timeout=15,
            )
            if r.status_code == 200:
                logger.info("VS Code: disabled startup and recommendation toasts")
            else:
                logger.warning(
                    "VS Code config returned status %d; continuing.",
                    r.status_code,
                )
        except Exception as e:
            logger.warning("VS Code config failed (non-fatal): %s", e)

    # Suppress LibreOffice's "Use ODF Format!/Use Foreign Format!" save dialog.
    # Without WarnAlienFormat=false, Ctrl+S on .xlsx/.docx/.pptx pops a modal
    # that blocks the save handshake during evaluator postconfig, leaving the
    # file unchanged on disk and producing false-negative 0.0 scores.
    #
    # Also disable the legacy OpenGL VCL canvas (DisableOpenGL=true). This VM
    # image has no real GPU (virtio-vga, no virgl), so any code path that
    # still probes/uses OpenGL falls through to software Mesa (llvmpipe) —
    # a known LibreOffice crash source under scheduling jitter (see the
    # sporadic "Document Recovery" crashes hit during chart creation and
    # image edits in libreoffice_calc/impress runs, ~4% of attempts since
    # 2026-06-15). Skia is not the active renderer here (schema default
    # UseSkia=false), so OpenGL is the one confirmed GPU-adjacent path left.
    if os.getenv("OSWORLD_LIBREOFFICE_DETERMINISTIC", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    ):
        libreoffice_cfg_cmd = (
            "mkdir -p ~/.config/libreoffice/4/user && "
            "python3 - <<'PYEOF'\n"
            "import pathlib, re\n"
            "p = pathlib.Path.home() / '.config/libreoffice/4/user/registrymodifications.xcu'\n"
            "ITEMS = [\n"
            "    ("
            "'<item oor:path=\"/org.openoffice.Office.Common/Save/Document\">'"
            '\'<prop oor:name="WarnAlienFormat" oor:op="fuse">\''
            "'<value>false</value></prop></item>',\n"
            "        r'<item[^>]*oor:path=\"/org\\.openoffice\\.Office\\.Common/Save/Document\"[^>]*>'\n"
            "        r'(?:(?!</item>).)*?oor:name=\"WarnAlienFormat\"(?:(?!</item>).)*?</item>',\n"
            "    ),\n"
            "    ("
            "'<item oor:path=\"/org.openoffice.Office.Common/VCL\">'"
            '\'<prop oor:name="DisableOpenGL" oor:op="fuse">\''
            "'<value>true</value></prop></item>',\n"
            "        r'<item[^>]*oor:path=\"/org\\.openoffice\\.Office\\.Common/VCL\"[^>]*>'\n"
            "        r'(?:(?!</item>).)*?oor:name=\"DisableOpenGL\"(?:(?!</item>).)*?</item>',\n"
            "    ),\n"
            "]\n"
            "HEADER = (\n"
            '    \'<?xml version="1.0" encoding="UTF-8"?>\\n\'\n'
            "    '<oor:items xmlns:oor=\"http://openoffice.org/2001/registry\"'\n"
            "    ' xmlns:xs=\"http://www.w3.org/2001/XMLSchema\"'\n"
            "    ' xmlns:xsi=\"http://www.w3.org/2001/XMLSchema-instance\">'\n"
            ")\n"
            "if p.exists():\n"
            "    txt = p.read_text(encoding='utf-8')\n"
            "else:\n"
            "    txt = HEADER + '</oor:items>\\n'\n"
            "for item, pattern in ITEMS:\n"
            "    pat = re.compile(pattern, re.DOTALL)\n"
            "    if pat.search(txt):\n"
            "        txt = pat.sub(item, txt)\n"
            "    elif '</oor:items>' in txt:\n"
            "        txt = txt.replace('</oor:items>', item + '</oor:items>', 1)\n"
            "    else:\n"
            "        txt = HEADER + item + '</oor:items>\\n'\n"
            "p.write_text(txt, encoding='utf-8')\n"
            "PYEOF\n"
        )
        try:
            r = requests.post(
                url,
                json={"command": libreoffice_cfg_cmd, "shell": True},
                timeout=15,
            )
            if r.status_code == 200:
                logger.info(
                    "LibreOffice: set WarnAlienFormat=false, DisableOpenGL=true"
                )
            else:
                logger.warning(
                    "LibreOffice config returned status %d; continuing.",
                    r.status_code,
                )
        except Exception as e:
            logger.warning("LibreOffice config failed (non-fatal): %s", e)

    # Drop a Chrome managed-policy file to suppress non-deterministic prompts
    # such as geolocation, sign-in nudges, promo tabs, and default-browser UI.
    if os.getenv("OSWORLD_CHROME_DETERMINISTIC", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    ):
        chrome_policy_json = json.dumps(
            {
                "DefaultGeolocationSetting": 2,
                "DefaultNotificationsSetting": 2,
                "DefaultPopupsSetting": 2,
                "PromotionalTabsEnabled": False,
                "BrowserSignin": 0,
                "DefaultBrowserSettingEnabled": False,
                "SigninInterceptionEnabled": False,
                "MetricsReportingEnabled": False,
            },
            indent=2,
        )
        pw = shlex.quote(self.client_password or "password")
        chrome_policy_cmd = (
            f"cat > /tmp/osworld_det.json <<'PEOF'\n"
            f"{chrome_policy_json}\n"
            f"PEOF\n"
            f"for d in /etc/opt/chrome/policies/managed "
            f"/etc/chromium/policies/managed "
            f"/etc/chromium-browser/policies/managed; do "
            f'echo {pw} | sudo -S mkdir -p "$d" 2>/dev/null; '
            f"echo {pw} | sudo -S install -m 644 /tmp/osworld_det.json "
            f'"$d/osworld_deterministic.json" 2>/dev/null; '
            f"done; rm -f /tmp/osworld_det.json"
        )
        try:
            r = requests.post(
                url,
                json={"command": chrome_policy_cmd, "shell": True},
                timeout=15,
            )
            if r.status_code == 200:
                logger.info(
                    "Chrome determinism policy written "
                    "(geolocation/signin/promo prompts blocked)"
                )
            else:
                logger.warning(
                    "Chrome determinism policy write returned status %d; continuing.",
                    r.status_code,
                )
        except Exception as e:
            logger.warning("Chrome determinism policy write failed (non-fatal): %s", e)

    # H1/H2 diagnostic: optionally install a /usr/local/bin/google-chrome wrapper
    # that injects single-process + software-compositor flags.
    if os.getenv("GT_ROLLOUT_CHROME_SINGLEPROC", "0").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    ):
        pw = shlex.quote(self.client_password or "password")
        wrapper_cmd = (
            f"cat > /tmp/chrome_wrap.sh <<'WEOF'\n"
            f"#!/bin/bash\n"
            f"exec /usr/bin/google-chrome-stable "
            f"--single-process --disable-gpu-compositing "
            f"--use-gl=swiftshader --disable-gpu-rasterization "
            f'--disable-accelerated-2d-canvas "$@"\n'
            f"WEOF\n"
            f"chmod +x /tmp/chrome_wrap.sh; "
            f"echo {pw} | sudo -S install -m 755 /tmp/chrome_wrap.sh "
            f"/usr/local/bin/google-chrome 2>/dev/null; "
            f"rm -f /tmp/chrome_wrap.sh; "
            f"ls -la /usr/local/bin/google-chrome"
        )
        try:
            r = requests.post(
                url,
                json={"command": wrapper_cmd, "shell": True},
                timeout=15,
            )
            if r.status_code == 200:
                logger.info(
                    "GT_ROLLOUT_CHROME_SINGLEPROC=1: installed google-chrome wrapper "
                    "with single-process/software-compositor flags"
                )
            else:
                logger.warning(
                    "Chrome single-process wrapper install returned status %d; continuing.",
                    r.status_code,
                )
        except Exception as e:
            logger.warning(
                "Chrome single-process wrapper install failed (non-fatal): %s", e
            )

    # Disable VLC's "resize interface to video size" (qt-video-autoresize).
    # Default this on for every run so normal and GT-rollout task setup produce
    # the same window geometry. OSWORLD_VLC_DETERMINISTIC=0 remains an opt-out.
    if _env_flag_enabled("OSWORLD_VLC_DETERMINISTIC"):
        vlc_cfg_cmd = (
            "mkdir -p ~/.config/vlc && "
            "python3 - <<'PYEOF'\n"
            "import pathlib, re\n"
            "p = pathlib.Path.home() / '.config/vlc/vlcrc'\n"
            "txt = p.read_text() if p.exists() else ''\n"
            "# Force these keys regardless of whether they were already set\n"
            "overrides = {\n"
            "    'qt-video-autoresize': '0',\n"
            "    'video-title-show': '0',\n"
            "    'qt-privacy-ask': '0',\n"
            "    'qt-updates-notif': '0',\n"
            "}\n"
            "for key, val in overrides.items():\n"
            "    pat = re.compile(rf'^#?\\s*{re.escape(key)}\\s*=.*$', re.M)\n"
            "    line = f'{key}={val}'\n"
            "    txt = pat.sub(line, txt) if pat.search(txt) else (txt + ('\\n' if txt and not txt.endswith('\\n') else '') + line + '\\n')\n"
            "p.write_text(txt)\n"
            "PYEOF\n"
        )
        try:
            r = requests.post(
                url,
                json={"command": vlc_cfg_cmd, "shell": True},
                timeout=15,
            )
            if r.status_code == 200:
                logger.info(
                    "VLC: set qt-video-autoresize=0 + related determinism flags"
                )
            else:
                logger.warning(
                    "VLC config returned status %d; continuing.",
                    r.status_code,
                )
        except Exception as e:
            logger.warning("VLC config failed (non-fatal): %s", e)


def prewarm_gimp(self) -> None:
    """Pre-warm GIMP so the first `gimp <file>` the agent runs takes ~3s
    instead of ~5s, keeping it under the adaptive_settle 5s cap.

    Called from DesktopEnv.reset only for tasks whose related_apps include
    gimp; it costs ~8s per VM boot and helps no other app.
    """
    if not _env_flag_enabled("OSWORLD_PREWARM_GIMP"):
        return
    url = f"http://{self.vm_ip}:{self.server_port}/execute"
    prewarm_timeout_s = _positive_float_env("OSWORLD_PREWARM_GIMP_TIMEOUT_S", 8.0)
    prewarm_timeout = _format_shell_duration(prewarm_timeout_s)
    request_timeout_s = prewarm_timeout_s + 5.0
    t0_prewarm = time.time()
    prewarm_cmd = (
        f'marker="$HOME/{GIMP_CACHE_WARM_MARKER_REL}"; '
        'if [ -f "$marker" ]; then '
        'echo "GIMP first-run cache marker exists; skipping runtime pre-warm."; '
        "exit 0; "
        "fi; "
        f"DISPLAY=:0 timeout {prewarm_timeout} gimp --no-splash --new-instance "
        "--batch='(gimp-quit 0)' >/tmp/gimp_prewarm.log 2>&1"
    )
    try:
        r = requests.post(
            url,
            json={"command": prewarm_cmd, "shell": True},
            timeout=request_timeout_s,
        )
        prewarm_s = time.time() - t0_prewarm
        if r.status_code == 200:
            try:
                result = r.json()
            except Exception:
                result = {}
            returncode = result.get("returncode", 0)
            if returncode == 0:
                output = str(result.get("output", ""))
                if "GIMP first-run cache marker exists" in output:
                    logger.info("GIMP pre-warm skipped; image cache marker exists.")
                else:
                    logger.info(
                        "GIMP pre-warm completed in %.1fs "
                        "(cold binary+plugin+font cache populated).",
                        prewarm_s,
                    )
            else:
                logger.warning(
                    "GIMP pre-warm returned code %s (%.1fs, cap %.1fs); continuing.",
                    returncode,
                    prewarm_s,
                    prewarm_timeout_s,
                )
        else:
            logger.warning(
                "GIMP pre-warm returned status %d (%.1fs); continuing.",
                r.status_code,
                prewarm_s,
            )
    except Exception as e:
        logger.warning("GIMP pre-warm failed (non-fatal): %s", e)
