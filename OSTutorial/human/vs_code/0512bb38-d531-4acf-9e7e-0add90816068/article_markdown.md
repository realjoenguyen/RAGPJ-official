## Install from a VSIX
You can manually install a VS Code extension packaged in a `.vsix` file. Using the **Install from VSIX** command in the Extensions view command dropdown, or the **Extensions: Install from VSIX** command in the **Command Palette**, point to the `.vsix` file. 
You can also install using the VS Code `--install-extension` command-line switch providing the path to the `.vsix` file.
Bash
```
code --install-extension myextension.vsix
```
You may provide the `--install-extension` multiple times on the command line to install multiple extensions at once.
Note
When you install an extension via VSIX, [auto update](https://code.visualstudio.com/docs/configure/extensions/extension-marketplace#_extension-auto-update) for that extension is disabled by default.
If you'd like to learn more about packaging and publishing extensions, see our [Publishing Extensions](https://code.visualstudio.com/api/working-with-extensions/publishing-extension) article in the Extension API.