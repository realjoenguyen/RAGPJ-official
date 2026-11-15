# Changes against upstream OSWorld

Generated from `task_changes.jsonl` and `function_changes.jsonl`.

## Task JSON

### chrome

| Task | Kinds | Keys changed | Summary | Upstream PR |
|---|---|---|---|---|
| `1704f00f-79e6-43a7-961b-cedd3724d5fd` | wrong_data_fixed |  |  |  |
| `2888b4e6-5b47-4b57-8bf5-c73827890774` | wrong_data_fixed |  |  |  |
| `3299584d-8f11-4457-bf4c-ce98f7600250` | task_json | `config` | We guard jq installation with command detection and apt-get fallback, making setup idempotent across images. |  |
| `35253b65-1c19-4304-8aa4-6884b8218fc0` | task_json, fork_local | `proxy` |  |  |
| `47543840-672a-467d-80df-8f7c3b9788c9` | task_json, fork_local | `proxy` |  |  |
| `59155008-fe71-45ec-8a8f-dc35497b6aa8` | task_json | `evaluator` | We replace one BabyCenter URL expectation with a two-URL list, accepting the page's optional anchor variant. |  |
| `6766f2b8-8a72-417f-a9e5-56fcaa735837` | task_json | `config` | We make unzip installation idempotent and stop deleting and extracting the extension during setup, leaving that work to the task. |  |
| `6c4c23a1-42a4-43cc-9db1-2f86ff3738cc` | task_json | `evaluator`, `proxy` | We replace brittle Delta CSS extraction with text regexes, update date/category expectations, and enable proxy for this sensitive site. |  |
| `7a5a7856-f1b6-42a4-ade9-1ca81ca0f263` | task_json, fork_local | `proxy` |  |  |
| `7b6c7e24-c58a-49fc-a5bb-d57b80e5b4c3` | wrong_data_fixed |  |  |  |
| `93eabf48-6a27-4cb6-b963-7d5fe1e0d3a9` | task_json | `evaluator` | We narrow Chrome appearance evaluation to light-mode matching, removing the system alternative and active appearance-URL check. | 577 |
| `9656a811-9b5b-4ddf-99c7-5117bcef0626` | task_json | `config` | We guard jq installation with command detection and apt-get fallback, making setup idempotent across images. |  |
| `a96b564e-dbe9-42c3-9ccf-b4498073438a` | wrong_data_fixed |  |  |  |
| `b7895e80-f4d1-4648-bee0-4eb45a6f1fa8` | task_json | `evaluator` | We require both evaluator rules to be present in the result, tightening TripAdvisor matching semantics. |  |
| `c1fa57f3-c3db-4596-8f09-020701085416` | wrong_data_fixed |  |  |  |
| `e1e75309-3ddb-4d09-92ec-de869c928143` | task_json, fork_local | `proxy` |  |  |
| `f3b19d1e-2d48-44e9-b4e1-defcae1a0197` | task_json, fork_local | `proxy` |  |  |
| `f5d96daf-83a8-4c86-9686-bada31fc66ab` | wrong_data_fixed |  |  |  |
| `fc6d8143-9452-4171-9459-7f515143419a` | task_json, fork_local | `proxy` |  |  |

### gimp

| Task | Kinds | Keys changed | Summary | Upstream PR |
|---|---|---|---|---|
| `2a729ded-3296-423d-aec4-7dd55ed5fbb3` | task_json | `config` | We add a four-second startup wait and press Enter before the GIMP task, attempting to advance initial setup automatically. |  |
| `72f83cdc-bf76-4531-9a1b-eb893a13f8aa` | task_json | `evaluator` | We activate the GIMP window by its shorter actual title, matching single-window mode instead of the full application name. |  |
| `d16c99dc-2a1e-46f2-b350-d97c86c85c15` | task_json | `evaluator` | We activate the GIMP window by its shorter actual title, matching single-window mode instead of the full application name. |  |
| `f723c744-e62c-4ae6-98d1-750d3cd7d79d` | task_json | `evaluator` | We activate the GIMP window by its shorter actual title, matching single-window mode instead of the full application name. |  |

### libreoffice_calc

| Task | Kinds | Keys changed | Summary | Upstream PR |
|---|---|---|---|---|
| `1334ca3e-f9e3-4db8-9ca7-b4c653be7d17` | wrong_data_fixed |  |  |  |
| `30e3e107-1cfb-46ee-a755-2cd080d7ba6a` | task_json | `evaluator` | We replace an upstream cell check with a pivot-table rule covering separate RNSheet2 and ENSheet2 sheets, matching the workbook structure. | 562 |
| `3a7c8185-25c1-4941-bd7b-96e823c9f21f` | wrong_data_fixed |  |  |  |
| `42e0a640-4f19-4b28-973d-729602b5a4a7` | wrong_data_fixed |  |  |  |
| `7e429b8d-a3f0-4ed0-9b58-08957d00b127` | wrong_data_fixed |  |  |  |

### libreoffice_impress

| Task | Kinds | Keys changed | Summary | Upstream PR |
|---|---|---|---|---|
| `0f84bef9-9790-432e-92b7-eece357603fb` | wrong_data_fixed |  |  |  |
| `3161d64e-3120-47b4-aaad-6a764a92493b` | wrong_data_fixed |  |  |  |
| `358aa0a7-6677-453f-ae35-e440f004c31e` | wrong_data_fixed |  |  |  |
| `73c99fb9-f828-43ce-b87a-01dc07faa224` | task_json, wrong_data_fixed | `evaluator` | We switch the gold presentation from remote cloud_file retrieval to a repository-local file, avoiding external dependency. |  |
| `841b50aa-df53-47bd-a73a-22d3a9f73160` | task_json | `evaluator` | We press Escape before saving and wait 4.5 seconds instead of 0.5, allowing Impress dialogs or state changes to settle. |  |
| `af2d657a-e6b3-4c6a-9f67-9e3ed015974c` | wrong_data_fixed |  |  |  |

### libreoffice_writer

| Task | Kinds | Keys changed | Summary | Upstream PR |
|---|---|---|---|---|
| `0b17a146-2934-46c7-8727-73ff6b6483e8` | wrong_data_fixed |  |  |  |
| `8472fece-c7dd-4241-8d65-9b3cd1a0b568` | wrong_data_fixed |  |  |  |
| `936321ce-5236-426a-9a20-e0e3c5dc536f` | task_json | `evaluator` | We activate the Writer document without its _Gold suffix, matching the actual opened filename. | 557 |
| `e528b65e-1107-4b8c-8988-490e4fece599` | wrong_data_fixed |  |  |  |

### multi_apps

| Task | Kinds | Keys changed | Summary | Upstream PR |
|---|---|---|---|---|
| `0e5303d4-8820-42f6-b18d-daf7e633de21` | task_json, fork_local | `proxy` |  |  |
| `185f29bd-5da0-40a6-b69c-ba7f4e0324ef` | task_json | `evaluator` | We replace upstream employee form values with source-xlsx values because upstream PR #536's expected forms contradict the source workbook. |  |
| `1f18aa87-af6f-41ef-9853-cdb8f32ebdea` | wrong_data_fixed |  |  |  |
| `236833a3-5704-47fc-888c-4f298f09f799` | task_json, fork_local | `proxy` |  |  |
| `26660ad1-6ebb-4f59-8cba-a8432dfe8d38` | task_json, fork_local | `proxy` |  |  |
| `2b9493d7-49b8-493a-a71b-56cd1f4d6908` | task_json | `config` | We replace native document opening with a DISPLAY-aware background xdg-open command, making Writer launch explicit in the VM. |  |
| `337d318b-aa07-4f4f-b763-89d9a2dd013f` | wrong_data_fixed |  |  |  |
| `36037439-2044-4b50-b9d1-875b5a332143` | task_json, wrong_data_fixed | `config` | We add a socat Chrome CDP bridge after opening the paper, supporting Google Scholar navigation while retaining proxy for reCAPTCHA protection. |  |
| `3e3fc409-bff3-4905-bf16-c968eee3f807` | task_json | `evaluator` | We replace sheet_data with sheet_fuzzy evaluation, using the evaluator's fuzzy spreadsheet matching instead of upstream's detailed rule list. | 561 |
| `3f05f3b9-29ba-4b6b-95aa-2204697ffc06` | task_json, fork_local | `proxy` |  |  |
| `42d25c08-fb87-4927-8b65-93631280a26f` | task_json | `evaluator`, `proxy` | We add robust EPUB candidate staging and disable proxy for this benign local workflow; the proxy choice follows harness policy, not upstream. | 560 |
| `42f4d1c7-4521-4161-b646-0a8934e36081` | task_json, wrong_data_fixed | `evaluator` | We match the extension's mattn.Lisp casing and use an exact grep token instead of upstream's case-insensitive lisp containment check. |  |
| `58565672-7bfe-48ab-b828-db349231de6b` | wrong_data_fixed |  |  |  |
| `5df7b33a-9f77-4101-823e-02f863e1c1ae` | wrong_data_fixed |  |  |  |
| `6f4073b8-d8ea-4ade-8a18-c5d1d5d5aa9a` | task_json | `evaluator` | We remove the remote gold workbook download and instead activate the result workbook before saving, relying on embedded expected city rules. |  |
| `74d5859f-ed66-4d3e-aa0e-93d7a592ce41` | task_json, fork_local | `proxy` |  |  |
| `7f35355e-02a6-45b5-b140-f0be698bcf85` | task_json | `evaluator` | We change the expected artifact from cwd-relative local_file to repo-root-relative repo_file, using this repository's getter. |  |
| `7ff48d5b-2df2-49da-b500-a5150ffc7f18` | task_json | `evaluator` | We require exactly five expected entries, making the evaluator reject results with an incorrect number of records. | 556 |
| `81c425f5-78f3-4771-afd6-3d2973825947` | wrong_data_fixed |  |  |  |
| `873cafdd-a581-47f6-8b33-b9696ddb7b05` | wrong_data_fixed |  |  |  |
| `9219480b-3aed-47fc-8bac-d2cffc5849f7` | task_json | `evaluator` | We add deterministic evaluator random seeds 0, 5, 14, and 19, stabilizing repeated evaluation behavior. |  |
| `a0b9dc9c-fc07-4a88-8c5d-5e3ecad91bcb` | task_json, fork_local | `proxy` |  |  |
| `a503b07f-9119-456b-b75d-f5146737d24f` | wrong_data_fixed |  |  |  |
| `a74b607e-6bb5-4ea8-8a7c-5d97c7bbcd2a` | task_json | `config` | We guard unzip installation with command detection while preserving extension extraction and cleanup, making setup idempotent. |  |
| `aad10cd7-9337-4b62-b704-a857848cedf2` | task_json | `evaluator` | We replace strict Writer activation plus blind save with a wmctrl-guarded save, avoiding failure when the expected window is absent. |  |
| `ce2b64a2-ddc1-4f91-8c7d-a88be7121aac` | wrong_data_fixed |  |  |  |
| `d1acdb87-bb67-4f30-84aa-990e56a09c92` | task_json, fork_local | `proxy` |  |  |
| `da52d699-e8d2-4dc5-9191-a2199e0b6a9b` | task_json, fork_local | `proxy` |  |  |
| `da922383-bfa4-4cd3-bbad-6bebab3d7742` | task_json, fork_local | `proxy` |  |  |
| `dd60633f-2c72-42ba-8547-6f2c8cb0fdb0` | task_json, fork_local | `proxy` |  |  |
| `deec51c9-3b1e-4b9e-993c-4776f20e8bb2` | task_json | `evaluator` | We expand spreadsheet matching ranges from C2:C3 and A2:A3 to C2:C5 and A2:A5, covering all five local rows. | 559 |
| `df67aebb-fb3a-44fd-b75b-51b6012df509` | task_json, wrong_data_fixed, fork_local | `proxy` |  |  |
| `e2392362-125e-4f76-a2ee-524b183a3412` | task_json, fork_local | `proxy` |  |  |
| `ee9a3c83-f437-4879-8918-be5efbb9fac7` | wrong_data_fixed |  |  |  |
| `f7dfbef3-7697-431c-883a-db8583a4e4f9` | task_json, wrong_data_fixed | `evaluator` | We extend shell-history matching to accept lowriter alongside soffice and libreoffice, covering another valid LibreOffice binary. | 558 |
| `f8cfa149-d1c1-4215-8dac-4a0932bad3c2` | task_json, fork_local | `proxy` |  |  |

### thunderbird

| Task | Kinds | Keys changed | Summary | Upstream PR |
|---|---|---|---|---|
| `10a730d5-d414-4b40-b479-684bed1ae522` | wrong_data_fixed |  |  |  |
| `7b1e1ff9-bb85-49be-b01d-d6424be18cd0` | wrong_data_fixed |  |  |  |
| `a1af9f1c-50d5-4bc3-a51e-4d9b425ff638` | task_json | `evaluator` | We replace infeasible Thunderbird evaluation with preference-file inspection, then close the mail window before checking saved account settings. | 576 |
| `dd84e895-72fd-4023-a336-97689ded257c` | wrong_data_fixed |  |  |  |

### vlc

| Task | Kinds | Keys changed | Summary | Upstream PR |
|---|---|---|---|---|
| `d06f0d4d-2cd5-4ede-8de9-598629438c6e` | wrong_data_fixed |  |  |  |
| `fba2c100-79e8-42df-ae74-b592418d54f4` | wrong_data_fixed |  |  |  |

### vs_code

| Task | Kinds | Keys changed | Summary | Upstream PR |
|---|---|---|---|---|
| `4e60007a-f5be-4bfc-9723-c39affa0a6d3` | task_json, fork_local | `proxy` |  |  |
| `eabc805a-bfcf-4460-b250-ac92135819f6` | task_json, fork_local | `proxy` |  |  |

## Evaluator functions

| Function | Status | Tasks | Summary |
|---|---|---|---|
| `get_vm_file` | changed | 218 |  |
| `get_cloud_file` | changed | 179 |  |
| `compare_table` | changed | 59 |  |
| `get_vm_command_line` | changed | 37 |  |
| `compare_pptx_files` | changed | 35 |  |
| `check_include_exclude` | changed | 22 |  |
| `exact_match` | changed | 15 |  |
| `compare_docx_files` | changed | 13 |  |
| `get_active_url_from_accessTree` | changed | 10 |  |
| `compare_pdfs` | changed | 9 |  |
| `get_rule_relativeTime` | changed | 9 |  |
| `is_expected_url_pattern_match` | changed | 9 |  |
| `get_cache_file` | changed | 8 |  |
| `get_vlc_config` | changed | 8 |  |
| `check_json_settings` | changed | 7 |  |
| `compare_images` | changed | 7 |  |
| `get_googledrive_file` | changed | 7 |  |
| `compare_text_file` | changed | 6 |  |
| `get_active_tab_html_parse` | changed | 6 |  |
| `is_extension_installed` | changed | 6 |  |
| `check_thunderbird_prefs` | changed | 5 |  |
| `get_active_tab_info` | changed | 5 |  |
| `check_url_and_content_include` | changed | 4 |  |
| `compare_csv` | changed | 4 |  |
| `compare_docx_tables` | changed | 4 |  |
| `get_active_tab_url_and_body_text` | changed | 4 |  |
| `get_gimp_config_file` | changed | 4 |  |
| `is_expected_active_tab` | changed | 4 |  |
| `check_accessibility_tree` | changed | 3 |  |
| `compare_archive` | changed | 3 |  |
| `compare_audios` | changed | 3 |  |
| `get_bookmarks` | changed | 3 |  |
| `get_open_tabs_info` | changed | 3 |  |
| `is_expected_bookmarks` | changed | 3 |  |
| `is_expected_tabs` | changed | 3 |  |
| `check_json_keybindings` | changed | 2 |  |
| `check_python_file_by_test_suite` | changed | 2 |  |
| `check_thunderbird_filter` | changed | 2 |  |
| `compare_image_list` | changed | 2 |  |
| `compare_line_spacing` | changed | 2 |  |
| `file_contains` | changed | 2 |  |
| `get_find_unpacked_extension_path` | changed | 2 |  |
| `get_repo_file` | added | 2 |  |
| `get_vlc_playing_info` | changed | 2 |  |
| `get_vm_wallpaper` | changed | 2 |  |
| `get_vscode_config` | changed | 2 |  |
| `is_in_list` | changed | 2 |  |
| `is_vlc_playing` | changed | 2 |  |
| `match_in_list` | changed | 2 |  |
| `check_continuation_line_indent_no_bullet` | changed | 1 |  |
| `check_font_size` | changed | 1 |  |
| `check_gnome_favorite_apps` | changed | 1 |  |
| `check_history_deleted` | changed | 1 |  |
| `check_left_panel` | changed | 1 |  |
| `check_line_number` | changed | 1 |  |
| `check_moved_jpgs` | changed | 1 |  |
| `check_mp3_meta` | changed | 1 |  |
| `check_pdf_pages` | changed | 1 |  |
| `check_qt_slider_colours` | changed | 1 |  |
| `check_structure_sim_with_threshold` | changed | 1 |  |
| `check_textbox_on_leftside` | changed | 1 |  |
| `check_triangle_position` | changed | 1 |  |
| `compare_conference_city_in_order` | changed | 1 |  |
| `compare_docx_paper_records` | changed | 1 |  |
| `compare_epub_semantic` | changed | 1 |  |
| `compare_htmls` | changed | 1 |  |
| `compare_image_text` | changed | 1 |  |
| `compare_pdf_form_fields` | changed | 1 |  |
| `compare_pdf_images` | changed | 1 |  |
| `compare_pptx_files_robust` | changed | 1 |  |
| `compare_pptx_files_tolerant` | changed | 1 |  |
| `compare_python_pure_text` | changed | 1 |  |
| `compare_references_gain` | changed | 1 |  |
| `compare_result_files` | changed | 1 |  |
| `compare_table_records` | changed | 1 |  |
| `compare_videos` | changed | 1 |  |
| `compare_zip_files` | changed | 1 |  |
| `fuzzy_place_math` | changed | 1 |  |
| `get_chrome_appearance_mode_ui` | changed | 1 |  |
| `get_chrome_font_size` | changed | 1 |  |
| `get_cookie_data` | changed | 1 |  |
| `get_data_delete_automacally` | changed | 1 |  |
| `get_default_search_engine` | changed | 1 |  |
| `get_default_video_player` | changed | 1 |  |
| `get_enable_do_not_track` | changed | 1 |  |
| `get_enable_safe_browsing` | changed | 1 |  |
| `get_find_installed_extension_name` | changed | 1 |  |
| `get_gotoRecreationPage_and_get_html_content` | changed | 1 |  |
| `get_history` | changed | 1 |  |
| `get_info_from_website` | changed | 1 |  |
| `get_new_startup_page` | changed | 1 |  |
| `get_page_info` | changed | 1 |  |
| `get_pdf_from_url` | changed | 1 |  |
| `get_profile_name` | changed | 1 |  |
| `get_vm_command_error` | changed | 1 |  |
| `is_added_to_steam_cart` | changed | 1 |  |
| `is_cookie_deleted` | changed | 1 |  |
| `is_expected_active_tab_approximate` | changed | 1 |  |
| `is_expected_installed_extensions` | changed | 1 |  |
| `is_expected_search_query` | changed | 1 |  |
| `is_in_vm_clickboard` | changed | 1 |  |
| `is_shortcut_on_desktop` | changed | 1 |  |
| `is_utc_0` | changed | 1 |  |
| `literal_match` | changed | 1 |  |

## Setup functions

| Function | Status | Tasks | Summary |
|---|---|---|---|
| `_download_setup` | changed | 264 |  |
| `_execute_setup` | changed | 250 |  |
| `_activate_window_setup` | changed | 195 |  |
| `_launch_setup` | changed | 176 |  |
| `_open_setup` | changed | 151 |  |
| `_chrome_open_tabs_setup` | changed | 53 |  |
| `_close_window_setup` | changed | 9 |  |
| `_googledrive_setup` | changed | 8 |  |
| `_login_setup` | changed | 8 |  |
| `_chrome_inject_js_setup` | changed | 2 |  |
| `_chrome_close_tabs_setup` | changed | 1 |  |
| `_update_browse_history_setup` | changed | 1 |  |
