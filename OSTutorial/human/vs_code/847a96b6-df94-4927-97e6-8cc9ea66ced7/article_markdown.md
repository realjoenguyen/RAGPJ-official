## Multi-root workspaces
[Multi-root workspaces](https://code.visualstudio.com/docs/editing/workspaces/multi-root-workspaces) are an advanced capability of VS Code that allows you to configure multiple distinct folders to be part of the same workspace. Instead of opening a folder as workspace, you open a `<name>.code-workspace` JSON file that lists all folders of the workspace. For example:
JSON
```
{
  "folders": [
    {
      "path": "my-folder-a"
    },
    {
      "path": "my-folder-b"
    }
  ]
}
```
![Multi-root workspace](images/multi-root-workspace.png)
_A multi-root workspace opened in VS Code_
> **Note:** The visual difference of having a folder opened versus opening a `.code-workspace` file can be subtle. To give you a hint that a `.code-workspace` file has been opened, some areas of the user interface (for example, the root of the File Explorer) show an extra **(Workspace)** suffix next to the name.
### Untitled multi-root workspaces
You can flexibly add or remove folders in your workspace. Start off by opening a folder in VS Code, and then later add more folders as you see fit.
![File Explorer context menu, highlighting options to add or remove folders to the workspace](images/add-remove-folder-in-workspace.png)
_File Explorer context menu for adding or removing a folder in a workspace_
Unless you have already opened a `.code-workspace` file, the first time you add a second folder to a workspace, VS Code automatically creates an _untitled_ workspace. In the background, VS Code automatically maintains a `untitled.code-workspace` file for you that contains all the folders and workspace settings from your current session. The workspace remains _untitled_ until you decide to save it to disk.
![Untitled multi-root workspace](images/untitled-workspace.png)
_An untitled multi-root workspace opened in VS Code_
> **Note:** There is no difference between an untitled workspace and a saved workspace, other than the fact that an untitled workspace is automatically created for you for your convenience, and will always restore until you save it. VS Code automatically deletes untitled workspaces (after asking you for confirmation) when you close a window in which an untitled workspace is opened.