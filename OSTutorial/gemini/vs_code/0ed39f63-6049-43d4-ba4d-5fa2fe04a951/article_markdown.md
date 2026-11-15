### Method 1: Using the Find and Replace Keyboard Shortcut (Most Effective)

1. **Open the Replace Bar**:
   - Press `Ctrl + H` inside Visual Studio Code to open the Find and Replace widget in the top-right corner of the editor.

2. **Enter Search and Replacement Terms**:
   - In the top input box (Find), type:
     ```text
     text
     ```
   - In the bottom input box (Replace), type:
     ```text
     test
     ```

3. **Verify Search Options**:
   - Ensure **Match Whole Word** (`Alt + W`) is turned off so all occurrences (including forms like `texts` and `texting`) are matched.
   - Ensure **Use Regular Expression** (`Alt + R`) is turned off.

4. **Execute Replace All**:
   - Press `Ctrl + Alt + Enter`, or click the **Replace All** icon located to the right of the replace input field (icon showing a sheet/lines with arrows).

5. **Save the File**:
   - Press `Ctrl + S` to save the changes to `/home/user/Desktop/vscode_replace_text.txt`.

---

### Method 2: Using the Application Menu Bar

1. **Open Replace via Menu**:
   - Click **Edit** in the top menu bar of Visual Studio Code and select **Replace**.

2. **Input Find and Replace Values**:
   - In the search field (Find) that appears in the upper right, enter:
     ```text
     text
     ```
   - In the replacement field below it (Replace), enter:
     ```text
     test
     ```

3. **Apply Replacement**:
   - Click the **Replace All** button on the far right of the Replace line.

4. **Save Changes**:
   - Click **File** in the top menu bar, then click **Save**.
