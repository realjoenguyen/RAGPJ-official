### Method 1: Automated Search and Replace (Using Regular Expressions)

1. **Highlight the First Paragraph**:
   * Click and drag your mouse across the entire first paragraph (from *"The purpose of the tutorial..."* to *"...proactive and talkative!"*) to select it.

2. **Open the Find and Replace Dialog**:
   * Press **`Ctrl + H`** (or click **Edit** in the top menu bar and select **Find and Replace...**).

3. **Configure Search Settings**:
   * If not already expanded, click **Other options** at the bottom of the dialog.
   * Check the box for **Current selection only**.
   * Check the box for **Regular expressions**.

4. **Replace Sentence Endings**:
   * **Handle periods**:
     * In the **Find** box, enter: `\. ` *(note the trailing space after the dot)*
     * In the **Replace** box, enter: `.\n\n`
     * Click **Replace All**.
   * **Handle exclamation marks**:
     * In the **Find** box, enter: `! ` *(note the trailing space after the exclamation mark)*
     * In the **Replace** box, enter: `!\n\n`
     * Click **Replace All**.

5. **Close and Save**:
   * Click the **Close** button (or press **`Esc`**) to close the dialog.
   * Press **`Ctrl + S`** (or click the **Save** floppy disk icon on the standard toolbar) to save your changes.

---

### Method 2: Manual Line Break Separation

1. In the first paragraph, locate the end of each sentence.
2. For each sentence boundary:
   * Click directly between the punctuation mark and the following space (or delete the space between the sentences).
   * Press **`Enter`** twice to move the next sentence down and create an empty line space between them.
   * Repeat this after each of the following sentences:
     1. After: `...related to our lectures.`
     2. After: `...develop your own ideas.`
     3. After: `...then you really understand it.`
     4. After: `...you don't!` (or `...you don’t!`)
     5. After: `...understood in class.`
     6. After: `...participation and contribution.`
3. Verify that each of the individual sentences sits on its own line separated by a blank line space.
4. Press **`Ctrl + S`** to save the document.
