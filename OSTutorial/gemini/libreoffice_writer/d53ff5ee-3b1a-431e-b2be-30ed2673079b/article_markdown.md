### Method 1: Using the Format Menu (Recommended)

1. **Select all text in the document:**
   * Press **Ctrl + A** on your keyboard (or click **Edit** > **Select All** in the top menu bar).
2. **Convert text to lowercase:**
   * Click **Format** in the top menu bar.
   * Hover over **Text** to expand the submenu.
   * Click **lowercase**.
3. **Save the document:**
   * Press **Ctrl + S** (or click **File** > **Save**) to save your changes.

---

### Method 2: Using the Right-Click Context Menu

1. **Select all text:**
   * Press **Ctrl + A**.
2. **Convert text to lowercase:**
   * Right-click anywhere within the highlighted/selected text.
   * Hover over **Text** in the context menu.
   * Select **lowercase**.
3. **Save the document:**
   * Press **Ctrl + S** (or click **File** > **Save**).

---

### Method 3: Targeting Only Uppercase Characters via Find & Replace

1. Press **Ctrl + H** (or go to **Edit** > **Find and Replace...**) to open the Find & Replace dialog.
2. In the **Find** field, enter:
   ```text
   [:upper:]
   ```
3. Under **Other options** (click to expand if hidden):
   * Check **Match case**.
   * Check **Regular expressions**.
4. Click **Find All** to select all uppercase letters across the document.
5. Close the Find & Replace dialog by clicking **Close** or pressing **Esc** (the matched uppercase letters will remain highlighted).
6. In the top menu bar, click **Format** > **Text** > **lowercase**.
7. Press **Ctrl + S** to save the changes.
