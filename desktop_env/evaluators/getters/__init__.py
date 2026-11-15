from __future__ import annotations

from importlib import import_module

from desktop_env import og_path

__path__.append(og_path(__name__))


_EXPORTS = {
    "get_info_from_website": "chrome_basic_getters",
    "get_default_search_engine": "chrome_basic_getters",
    "get_cookie_data": "chrome_basic_getters",
    "get_history": "chrome_basic_getters",
    "get_enabled_experiments": "chrome_basic_getters",
    "get_profile_name": "chrome_basic_getters",
    "get_chrome_language": "chrome_basic_getters",
    "get_chrome_font_size": "chrome_basic_getters",
    "get_chrome_color_scheme": "chrome_basic_getters",
    "get_chrome_appearance_mode_ui": "chrome_appearance_getters",
    "get_bookmarks": "chrome_tab_getters",
    "get_extensions_installed_from_shop": "chrome_tab_getters",
    "get_page_info": "chrome_tab_getters",
    "get_open_tabs_info": "chrome_tab_getters",
    "get_active_url_from_accessTree": "chrome_tab_getters",
    "_get_active_url_from_cdp": "chrome_tab_getters",
    "get_active_tab_info": "chrome_tab_getters",
    "get_active_tab_url_and_body_text": "chrome_tab_getters",
    "get_pdf_from_url": "chrome_file_getters",
    "get_chrome_saved_address": "chrome_file_getters",
    "get_shortcuts_on_desktop": "chrome_file_getters",
    "get_number_of_search_results": "chrome_file_getters",
    "get_googledrive_file": "chrome_file_getters",
    "get_enable_do_not_track": "chrome_file_getters",
    "get_enable_enhanced_safety_browsing": "chrome_file_getters",
    "get_enable_safe_browsing": "chrome_file_getters",
    "get_new_startup_page": "chrome_file_getters",
    "get_find_unpacked_extension_path": "chrome_file_getters",
    "get_find_installed_extension_name": "chrome_file_getters",
    "get_data_delete_automacally": "chrome_file_getters",
    "get_active_tab_html_parse": "chrome_html_getters",
    "get_gotoRecreationPage_and_get_html_content": "chrome_parse_getters",
    "get_active_tab_url_parse": "chrome_parse_getters",
    "get_url_dashPart": "chrome_parse_getters",
    "get_macys_product_url_parse": "chrome_parse_getters",
    "get_url_path_parse": "chrome_parse_getters",
    "get_cloud_file": "file",
    "get_vm_file": "file",
    "get_local_file": "file",
    "get_cache_file": "file",
    "get_content_from_vm_file": "file",
    "get_repo_file": "file",
    "get_vm_command_line": "general",
    "get_vm_terminal_output": "general",
    "get_vm_command_error": "general",
    "get_gimp_config_file": "gimp",
    "get_audio_in_slide": "impress",
    "get_background_image_in_slide": "impress",
    "get_vm_screen_size": "info",
    "get_vm_window_size": "info",
    "get_vm_wallpaper": "info",
    "get_list_directory": "info",
    "get_rule": "misc",
    "get_accessibility_tree": "misc",
    "get_rule_relativeTime": "misc",
    "get_time_diff_range": "misc",
    "get_replay": "replay",
    "get_vlc_playing_info": "vlc",
    "get_vlc_config": "vlc",
    "get_default_video_player": "vlc",
    "get_vscode_config": "vscode",
    "get_conference_city_in_order": "calc",
}

__all__ = sorted(_EXPORTS)


def __getattr__(name: str):
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(f"{__name__}.{module_name}"), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
