### Primary Method

1. In Visual Studio Code, click on line 6 of the currently open `Basic.lean` editor tab to place the cursor on `sorry`.
2. Replace `sorry` with the formal proof of theorem `MT_4`.
3. Press `Ctrl+Shift+Enter` (or click the Lean Infoview icon in the upper-right corner of the editor) to open the Lean Infoview and verify that all goals are closed with no errors.
4. Press `Ctrl+S` to save the file.

### Alternative

1. Open the integrated terminal by pressing `Ctrl+\`` (or via the top menu: `Terminal` > `New Terminal`).
2. Replace `sorry` in `Sci/Basic.lean` with the completed proof and save the file.
3. In the terminal, run `lake build` to verify that the project builds successfully without errors.
