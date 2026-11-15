The most efficient way to handle this without manual clicking is to use the **Regular Expressions** feature within the **Find & Replace** tool.
Since LibreOffice doesn't allow you to "Replace with Color" directly for two different categories at once, you’ll need to run two quick passes.
### The 2-Step Process
1. Press `Ctrl + H` to open the **Find & Replace** dialog.
2. Click **More Options** at the bottom and ensure **Regular Expressions** is checked.
---
### Step 1: Color the Vowels (Red)
* **Find:** `\b[aeiouAEIOU][:alpha:]*`
* *(This looks for any word starting with a vowel)*
* **Replace:** Leave this blank (do not type anything here).
* **Format:** 1. Click the **Format** button.
2. Go to the **Font Effects** tab.
3. Change **Font Color** to **Red**.
4. Click **OK**.
* **Action:** Click **Replace All**.
---
### Step 2: Color the Consonants (Blue)
* **Find:** `\b[^aeiouAEIOU[:space:][:punct:]][:alpha:]*`
* *(This looks for words starting with anything except a vowel, space, or punctuation)*
* **Replace:** Leave this blank.
* **Format:**
1. Click the **Format** button.
2. Change **Font Color** to **Blue**.
3. Click **OK**.
* **Action:** Click **Replace All**.
---
### Important Tips
* **Clear Formatting first:** If you have existing colors, it's best to select your text and press `Ctrl + M` to clear direct formatting before starting.
* **The "Format" Sticky:** After Step 1, make sure to click **No Format** in the Find & Replace dialog before setting the Blue color for Step 2, or it might try to find "Red" text to turn "Blue."