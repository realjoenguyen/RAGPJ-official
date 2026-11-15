import json
import logging
import os
import platform
import re
import sqlite3
import time
from typing import Any, Dict, List
from urllib.parse import parse_qs, unquote, urlparse

import lxml.etree
import requests
from lxml.cssselect import CSSSelector
from lxml.etree import _Element
from playwright.sync_api import TimeoutError, expect
from pydrive.auth import GoogleAuth
from pydrive.drive import GoogleDrive, GoogleDriveFile, GoogleDriveFileList

from desktop_env.evaluators.getters.chrome_common import (
    CHROME_PROXY_FLAGS,
    USE_CHROME_PAC_PROXY_MODE,
    _accessibility_ns_map,
    _build_chrome_launch_command,
    _resolve_cdp_host,
    _safe_sync_playwright,
    logger,
)


def _validate_ui_probe_result(mode, source, ui_modes):
    """Reject UI results whose normalized signals are absent or ambiguous."""
    if source == "ui-conflict":
        return None, "ui-conflict"
    if ui_modes is None:
        if source == "legacy":
            return mode, source
        return None, "ui-conflict"
    if not isinstance(ui_modes, list):
        return None, "ui-conflict"
    if not all(isinstance(item, str) for item in ui_modes):
        return None, "ui-conflict"

    unique_modes = set(ui_modes)
    allowed_modes = {"light", "dark", "system"}
    if source == "ui" and unique_modes == {mode} and unique_modes <= allowed_modes:
        return mode, source
    if not unique_modes and source != "ui":
        return mode, source
    return None, "ui-conflict"


def get_chrome_appearance_mode_ui(env, config: Dict[str, str]):
    """
    Read Chrome appearance mode from the settings UI (chrome://settings/appearance).
    Returns one of: "light", "dark", "system".
    Falls back to get_chrome_color_scheme if UI probing fails.
    """
    host = _resolve_cdp_host(env.vm_ip)
    port = env.chromium_port
    remote_debugging_url = f"http://{host}:{port}"
    logger.debug("chrome_appearance_mode_ui: connecting to %s", remote_debugging_url)

    js_probe = r"""
() => {
  const lower = (s) => String(s || '').toLowerCase();
  const allowedPrefPaths = new Set([
    'prefs.browser.theme.color_scheme',
    'prefs.browser.theme.color_scheme2',
    'prefs.extensions.theme.system_theme',
  ]);

  const inferFromText = (s) => {
    const t = lower(s);
    if (t.includes('light')) return 'light';
    if (t.includes('dark')) return 'dark';
    if (t.includes('device') || t.includes('system') || t.includes('default')) return 'system';
    return null;
  };

  const inferFromValue = (v) => {
    if (v === null || v === undefined) return null;
    const t = lower(v).trim();
    if (t === '1' || t === 'light') return 'light';
    if (t === '2' || t === 'dark') return 'dark';
    if (t === '0' || t === 'device' || t === 'system' || t === 'default' || t === 'gtk') return 'system';
    return inferFromText(v);
  };

  const pushMode = (arr, raw) => {
    const m = inferFromValue(raw);
    if (m) arr.push(m);
  };

  const collectShadowRoots = (root, acc) => {
    if (!root) return;
    const all = root.querySelectorAll('*');
    for (const el of all) {
      if (el.shadowRoot) {
        acc.push(el.shadowRoot);
        collectShadowRoots(el.shadowRoot, acc);
      }
    }
  };

  const modesFromPrefs = [];
  const modesFromUI = [];

  // 0) Explicit "Mode" control extraction (highest confidence).
  try {
    const roots = [document];
    collectShadowRoots(document, roots);

    // 0a) Controls bound to browser theme color scheme.
    const prefSelector = '[pref*="color_scheme"],[data-pref*="color_scheme"],[path*="color_scheme"]';
    for (const r of roots) {
      for (const el of r.querySelectorAll(prefSelector)) {
        pushMode(modesFromUI, el.value);
        pushMode(modesFromUI, el.getAttribute && el.getAttribute('value'));
        pushMode(modesFromUI, el.getAttribute && el.getAttribute('aria-label'));
        pushMode(modesFromUI, el.innerText || el.textContent || '');

        const selectEl = (el.tagName && el.tagName.toLowerCase() === 'select')
          ? el
          : (el.querySelector ? el.querySelector('select') : null);
        if (selectEl) {
          pushMode(modesFromUI, selectEl.value);
          if (selectEl.selectedOptions && selectEl.selectedOptions.length > 0) {
            pushMode(modesFromUI, selectEl.selectedOptions[0].textContent || '');
          }
        }
      }
    }

    // 0b) Parse "Mode" row text like:
    //   Mode
    //   Light
    const parseModeFromBlock = (txt) => {
      const lines = String(txt || '')
        .split('\n')
        .map(x => String(x || '').trim())
        .filter(Boolean);
      for (let i = 0; i < lines.length; i++) {
        if (lower(lines[i]) !== 'mode') continue;
        const sample = lines.slice(i + 1, i + 5);
        const found = [];
        for (const ln of sample) {
          const m = inferFromValue(ln);
          if (m) found.push(m);
        }
        const unique = [...new Set(found)];
        if (unique.length === 1) return unique[0];
      }
      return null;
    };
    for (const r of roots) {
      const mode = parseModeFromBlock(r.innerText || r.textContent || '');
      if (mode) modesFromUI.push(mode);
    }
  } catch (e0) {}

  // 1) Try settings-ui prefs recursively (WebUI internal state; can be stale)
  try {
    const ui = document.querySelector('settings-ui');
    const prefs = ui && ui.prefs ? ui.prefs : null;
    const visited = new Set();
    const walk = (obj, path) => {
      if (!obj || typeof obj !== 'object') return;
      if (visited.has(obj)) return;
      visited.add(obj);

      // Common pref leaf shapes: {key, value} or nested objects.
      if (Object.prototype.hasOwnProperty.call(obj, 'value')) {
        const v = obj.value;
        const p = lower(path);
        if (allowedPrefPaths.has(p)) {
          if (p.endsWith('extensions.theme.system_theme')) {
            // This flag tracks current system theme state (light/dark), not the
            // user's Chrome selection. Treat it as "system" signal only.
            modesFromPrefs.push('system');
          } else {
            pushMode(modesFromPrefs, v);
          }
        }
      }

      for (const [k, v] of Object.entries(obj)) {
        walk(v, path ? `${path}.${k}` : k);
      }
    };
    walk(prefs, 'prefs');
  } catch (e) {}

  // 2) Scan selected/checked controls through shadow DOM (visible selection = source of truth)
  try {
    const roots = [document];
    collectShadowRoots(document, roots);
    const candidates = [];
    const selector = '[selected],[checked],[aria-checked="true"],[aria-pressed="true"],[aria-selected="true"],option:checked';
    for (const r of roots) {
      for (const el of r.querySelectorAll(selector)) {
        const txt = (el.innerText || el.textContent || '').trim();
        const aria = (el.getAttribute('aria-label') || '').trim();
        if (txt) candidates.push(txt);
        if (aria && aria !== txt) candidates.push(aria);
      }
    }
    for (const t of candidates) {
      const m = inferFromText(t);
      if (m) modesFromUI.push(m);
    }
  } catch (e) {}

  // 3) Customise Chrome sidebar: find theme labels (Light/Dark/Device) and see which is selected
  try {
    const roots = [document];
    collectShadowRoots(document, roots);
    const selectedSelector = '[selected],[checked],[aria-checked="true"],[aria-selected="true"],.iron-selected,[slot="selected"],.selected,.checked';
    for (const r of roots) {
      const all = r.querySelectorAll('*');
      for (const el of all) {
        const txt = (el.innerText || el.textContent || '').trim();
        if (!/^(Light|Dark|Device|System|Default)$/i.test(txt)) continue;
        const m = inferFromText(txt);
        if (!m) continue;
        const isSelected = el.matches(selectedSelector) || el.closest(selectedSelector) ||
          (el.getAttribute && (el.getAttribute('aria-pressed') === 'true' || el.getAttribute('aria-selected') === 'true'));
        if (isSelected) { modesFromUI.push(m); continue; }
        const radio = el.closest('cr-radio-button, [role="radio"], [role="option"]');
        if (radio && (radio.checked === true || (radio.getAttribute && radio.getAttribute('aria-checked') === 'true')))
          modesFromUI.push(m);
      }
    }
  } catch (e2) {}

  // 4) Linux GTK integration: "Theme" row often displays "GTK" when using
  // the system/default theme. Treat this as "system".
  try {
    const roots = [document];
    collectShadowRoots(document, roots);
    for (const r of roots) {
      const scopeText = lower((r.innerText || r.textContent || '').trim());
      if (scopeText.includes('theme') && scopeText.includes('gtk')) {
        modesFromUI.push('system');
        break;
      }
    }
  } catch (e3) {}

  // 5) Direct select scan: find <select> with Light/Dark options regardless of attributes.
  // Robust fallback for Chrome versions where Polymer pref attrs aren't exposed in HTML.
  try {
    const roots = [document];
    collectShadowRoots(document, roots);
    for (const r of roots) {
      for (const sel of r.querySelectorAll('select')) {
        const opts = Array.from(sel.options);
        const hasLight = opts.some(o => lower(o.text).trim() === 'light');
        const hasDark = opts.some(o => lower(o.text).trim() === 'dark');
        if (hasLight && hasDark) {
          const m = inferFromValue(sel.value);
          if (m) { modesFromUI.push(m); break; }
          if (sel.selectedOptions && sel.selectedOptions.length > 0) {
            const m2 = inferFromText(sel.selectedOptions[0].text || sel.selectedOptions[0].textContent || '');
            if (m2) modesFromUI.push(m2);
          }
          break;
        }
      }
      if (modesFromUI.length) break;
    }
  } catch (e5) {}

  // Prefer visible UI selection over internal prefs (prefs can lag or show stale value).
  // Conflicting UI signals are ambiguous; never resolve them by priority.
  const pickMode = (arr) => {
    if (!Array.isArray(arr)) return null;
    const unique = [...new Set(arr)];
    return unique.length === 1 ? unique[0] : null;
  };

  const uiModes = [...new Set(modesFromUI)];
  if (uiModes.length > 1) {
    return { mode: null, source: 'ui-conflict', ui_modes: uiModes };
  }
  const uiMode = pickMode(modesFromUI);
  if (uiMode) {
    return { mode: uiMode, source: 'ui', ui_modes: uiModes };
  }

  const prefMode = pickMode(modesFromPrefs);
  if (prefMode) {
    return { mode: prefMode, source: 'prefs', ui_modes: [] };
  }

  return { mode: null, source: 'none', ui_modes: [] };
}
"""

    try:
        with _safe_sync_playwright() as p:
            try:
                browser = p.chromium.connect_over_cdp(remote_debugging_url)
                logger.debug("chrome_appearance_mode_ui: CDP connected, contexts=%d", len(browser.contexts))
            except Exception as _cdp_exc:
                logger.warning("chrome_appearance_mode_ui: connect_over_cdp failed: %s", _cdp_exc)
                # Fallback to file-based mode if Chrome CDP is unavailable.
                return get_chrome_color_scheme(env, config)

            page = browser.contexts[0].new_page()
            logger.debug("chrome_appearance_mode_ui: navigating to chrome://settings/appearance")
            page.goto("chrome://settings/appearance", wait_until="domcontentloaded", timeout=30000)
            logger.debug("chrome_appearance_mode_ui: page loaded, starting probe loop")
            # Keep polling briefly: Chrome may render theme controls and flush prefs asynchronously.
            # In practice this avoids flaky "dark" reads caused by stale prefs right after switching.
            mode = None
            source = "none"
            saw_dark_from_prefs = False
            for _ in range(8):
                page.wait_for_timeout(1000)
                probe_result = page.evaluate(js_probe)
                logger.debug("chrome_appearance_mode_ui probe raw result: %r", probe_result)

                ui_modes = None
                if isinstance(probe_result, dict):
                    mode = probe_result.get("mode")
                    source = probe_result.get("source", "unknown")
                    ui_modes = probe_result.get("ui_modes")
                elif isinstance(probe_result, str):
                    # Backward-compatible path in case JS returns only the mode string.
                    mode = probe_result
                    source = "legacy"
                else:
                    mode = None
                    source = "none"

                mode, source = _validate_ui_probe_result(mode, source, ui_modes)
                if source == "ui-conflict":
                    break

                if mode in {"light", "system"}:
                    break

                if mode == "dark":
                    # Trust explicit UI dark immediately; defer prefs-only dark and keep polling.
                    if source in {"ui", "legacy"}:
                        break
                    if source == "prefs":
                        saw_dark_from_prefs = True
                        continue
                    break

            if mode == "dark" and saw_dark_from_prefs and source == "prefs":
                # Last chance to avoid stale prefs-only dark if disk write landed late.
                # Re-read from file getter after poll window before returning.
                mode = get_chrome_color_scheme(env, config)
            # Navigate away and close the probe tab so the active-URL evaluator
            # sees what the agent last had open, not our chrome://settings page.
            try:
                page.goto("about:blank", wait_until="commit", timeout=3000)
                page.close()
            except Exception:
                pass
            try:
                browser.close()
            except Exception:
                if source == "ui-conflict":
                    return None
                raise

            if source == "ui-conflict":
                return None
            if mode in {"light", "dark", "system"}:
                return mode
            return get_chrome_color_scheme(env, config)
    except Exception as _outer_exc:
        logger.warning("chrome_appearance_mode_ui: outer exception, falling back to file: %s", _outer_exc)
        return get_chrome_color_scheme(env, config)
