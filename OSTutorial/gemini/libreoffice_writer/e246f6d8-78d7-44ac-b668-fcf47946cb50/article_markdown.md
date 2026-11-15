### Method 1: Find All Italicized Text and Change Font Size via Formatting Toolbar (Recommended)

1. Open the Find & Replace dialog by pressing **Ctrl + H** (or navigating to **Edit** > **Find and Replace...** in the top menu).
2. If any search criteria or formatting from previous searches exist:
   - Clear the **Find** and **Replace** text boxes so they are completely empty.
   - Click in the **Find** box and click the **No Format** button (if active).
   - Click in the **Replace** box and click the **No Format** button (if active).
3. Place the cursor inside the **Find** box.
4. Under the **Other options** section at the bottom, click the **Format...** button.
5. In the dialog window that appears:
   - Switch to the **Font** tab.
   - Under **Style** (for Western text font), select **Italic**.
   - Click **OK**.
   - Verify that *Italic* appears directly underneath the **Find** input box.
6. Click the **Find All** button. This will select every italicized word/phrase across the document.
7. Click the **Close** button (or the **X** icon) on the Find & Replace dialog to dismiss it without losing the selection.
8. On the top formatting toolbar, locate the **Font Size** dropdown box (currently showing `12 pt` or blank). Click the dropdown, select **14** (or type `14` and press **Enter**).

---

### Method 2: Replace Formatting Directly Using Regular Expressions

1. Open the Find & Replace dialog by pressing **Ctrl + H** (or **Edit** > **Find and Replace...**).
2. Under **Other options**, ensure the **Regular expressions** checkbox is checked.
3. Set up the search criteria:
   - Click into the **Find** box and type: `.+`
   - Click **Format...**, switch to the **Font** tab, select **Italic** under **Style**, and click **OK**.
4. Set up the replacement criteria:
   - Click into the **Replace** box and type: `&` (or `\0`, which represents the matched text).
   - Click **Format...**, switch to the **Font** tab, set **Style** to **Italic**, set **Size** to **14 pt**, and click **OK**.
5. Click **Replace All**.
6. Click **Close** on the Find & Replace dialog.
