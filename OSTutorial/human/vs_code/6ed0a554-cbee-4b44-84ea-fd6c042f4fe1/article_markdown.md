## Adding folders
It is easy to add another folder to your existing workspace. There are several gestures for adding folders:
### Add Folder to Workspace
The **File** > **Add Folder to Workspace** command brings up an Open Folder dialog to select the new folder.
![Add Root Folder](images/add-root-folder.png)
Once a root folder is added, the Explorer will show the new folder as a root in the File Explorer. You can right-click on any of the root folders and use the context menu to add or remove folders.
![Remove Root Folder](images/explorer-context.png)
The File Explorer should work and behave as before. You can move files between root folders and use any of the typical file operation actions provided in the context menu and the Explorer view.
Settings like files.exclude Open in VS Code Open in VS Code Insiders are supported for each root folder if configured, and across all folders if configured as global user setting.
### Drag and drop
You can use drag and drop to add folders to a workspace. Drag a folder to the File Explorer to add it to the current workspace. You can even select and drag multiple folders.
> **Note**: Dropping a single folder into the editor region of VS Code will still open the folder in single folder mode. If you drag and drop multiple folders into the editor region, a new multi-root workspace will be created.
You can also use drag and drop to reorder folders in the workspace.
### Multiple selection native file open dialogs
Opening multiple folders with your platform's native file open dialog will create a multi-root workspace.
### command line --add
Add a folder or multiple folders to the last active VS Code instance for a multi-root workspace.
Bash
```
  code --add vscode vscode-docs
```