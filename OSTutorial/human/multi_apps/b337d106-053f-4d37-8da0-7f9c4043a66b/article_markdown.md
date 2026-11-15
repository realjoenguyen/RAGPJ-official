## Instructions to Enable Persistent Line Numbers in Vim (Ubuntu)
1. **Search for Configuration Syntax**: Use the open Chrome browser to search for "how to enable absolute line numbers in vim permanently." Confirm that the required command for the configuration file is `set number`.
2. **Open the Vim Configuration File**: In the terminal, open the user-specific Vim configuration file by entering:
`vim ~/.vimrc`
3. **Edit the File**:
* Once the file is open, press `i` to enter **Insert Mode**.
* On a new line, type the command identified in Step 1: `set number`.
4. **Save and Exit**:
* Press the `Esc` key to exit Insert Mode.
* Type `:wq` and press `Enter` to write the changes and quit the editor.
5. **Verify the Changes**:
* Open any file (or a new test file) using Vim: `vim testfile`.
* Confirm that absolute line numbers now appear on the left-hand side by default.
* Type `:q` to exit.