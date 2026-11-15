## VS Code: Hide specific Files/Folders from the Left Sidebar
To hide specific files or folders from the left sidebar (explorer):
1.  Press `Ctrl` + `Shift` + `P` (or `Command` + `Shift` + `P` on macOS).
Note: you can also press `F1` to open the Command Palette.
2.  Type **user settings** and select **Preferences: Open User Settings**.
![open user settings](images/open-user-settings_6.webp)
You can also open the settings screen by pressing `Ctrl` + `,` on Windows and Linux or `Cmd` + `,` on macOS.
3.  Type **files exclude** into the search field.
4.  Under the **Files: Exclude** setting, click on the **Add Pattern** button to add a pattern to be excluded from the left sidebar
![search files exclude](images/search-files-exclude_3.webp)
For example, you can use the `**/node_modules` pattern to exclude `node_modules` folder from the sidebar.
![exclude node modules from left sidebar](images/exclude-node-modules-from-left-sidebar_3.webp)
The `**/` prefix excludes the `node_modules` directory from Explorer, even if it's nested.
If you only add a pattern of `node_modules`, then you'd only exclude the top-level `node_modules` directory.
Patterns can also be used to exclude specific files.
For example, `**/my-file.txt` would exclude the specified file from the top-level or any nested directory.
Similarly, `*.txt` would exclude all `.txt` files from the left sidebar.
A pattern of `**/my-file.*` would exclude all files that start with `my-file` regardless of the extension.
Conversely, if you want to show hidden files in the left sidebar (explorer), you have to search for **files exclude** and remove the pattern by clicking on the `X` icon.
![remove specific pattern](images/remove-specific-pattern_3.webp)
## [#](https://bobbyhadz.com/blog/vscode-hide-files-or-folders-from-left-sidebar?utm_source=chatgpt.com#using-your-settingsjson-file-to-hide-files-or-folders-from-explorer) Using your settings.json file to hide files or folders from Explorer
You can also hide specific files or folders from the left sidebar by adding the patterns to your [settings.json](https://bobbyhadz.com/blog/vscode-open-settings-json) file.
1.  Press `Ctrl` + `Shift` + `P` (or `Command` + `Shift` + `P` on macOS).
Note: you can also press `F1` to open the Command Palette.
2.  Type **user settings json**.
3.  Click on **Preferences: Open User Settings (JSON)**
![preferences open user settings](images/preferences-open-user-settings-json_3.webp)
4.  Use the following syntax to exclude folders from the left sidebar.
settings.json
```json
"files.exclude": {
  "**/my-custom-folder": true,
  "**/node_modules": true,
  "**/.DS_Store": true,
  "**/*.xyz": true
},
```
Make sure to remove the trailing comma if the `files.exclude` property comes last.
Note: if the `files.exclude` object is already defined in your `settings.json` file, you have to add the specific patterns to the existing object.
![specify files to exclude from explorer settings json](images/specify-files-to-exclude-from-explorer-settings-json_3.webp)
The `**/.DS_Store` pattern excludes all `.DS_Store` files from being shown in explorer, regardless if they are in a nested directory or at the top level.
The `**/*.xyz` pattern excludes all files that have a `.xyz` extension.
If you use Python, you might want to exclude `.pyc` files and `__pycache__` from being shown in Explorer.
settings.json
```json
"files.exclude": {
  "**/*.pyc": { "when": "$(basename).py" },
  "**/__pycache__": true
},
```
These are compilation files and folders that you don't need to access.
