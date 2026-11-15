### Method 1: Using Visual Studio Code with the Lean 4 Extension and InfoView (Recommended)

1. Wait for the Lean 4 language server to finish initializing (wait for the `[Activate Lean 4 Extension] Checking Lean version` popup in the bottom-right corner to disappear and the status bar to show Lean is ready).
2. Open the Lean InfoView by pressing `Ctrl+Shift+Enter` (or by clicking the **∀** / **Lean: Open InfoView** icon in the editor tab header bar in the top-right corner).
3. In the editor for `Sci/Basic.lean`, move the cursor to line 4 and select the placeholder keyword `sorry`.
4. Replace `sorry` with the formal tactic proof required to prove `theorem PT_2`.
5. Press `Ctrl+S` to save the file.
6. Check the InfoView panel on the right side to ensure that no errors are reported and the proof state displays "No goals" (or "Goals accomplished").

---

### Method 2: Editing in VS Code and Verifying via the Integrated Terminal

1. In the open `Sci/Basic.lean` editor, replace `sorry` under `theorem PT_2` with the completed proof.
2. Press `Ctrl+S` to save your changes.
3. Open an integrated terminal in VS Code by pressing `Ctrl+` ` ` (backtick) or selecting **Terminal** > **New Terminal** from the top menu bar.
4. In the terminal prompt, execute:
   ```bash
   lake build
   ```
5. Confirm that the Lake build finishes successfully with an exit code of `0` and without compiler errors or warnings.
