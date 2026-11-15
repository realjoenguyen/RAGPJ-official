# Change Decimal Separator to Comma in LibreOffice Calc
In LibreOffice Calc, the decimal separator is determined by the **Locale Setting**. To change the separator from a dot to a comma across the entire sheet without altering the underlying data, follow these steps:
---
### 1. Open the Options Menu
1. Go to the top menu and select **Tools > Options...** (on macOS, this is **LibreOffice > Preferences**).
2. Alternatively, press `Alt` + `F12`.
---
### 2. Navigate to Language Settings
1. In the sidebar on the left, click the **+** or arrow next to **Language Settings** to expand the category.
2. Select **Languages**.
---
### 3. Change the Locale Setting
1. Locate the **Locale setting** dropdown menu under the **Formats** section.
2. Change the current setting to a language/region that uses a comma as the decimal separator. Common choices include:
   * **German (Germany)**
   * **French (France)**
   * **Italian (Italy)**
3. Ensure the **Decimal separator key** checkbox is set to "Same as locale setting".
4. Click **OK**.
---
### 4. Verify the Sheet Update
1. All numeric values in your spreadsheet will immediately update. A value previously shown as `10.50` will now appear as `10,50`.
2. This change is visual and structural; your formulas will continue to function correctly using the new localized format.
---
### 5. Format Specific Cells (Alternative)
If you only wish to change the separator for specific cells without changing the global application settings:
1. Highlight the target cells.
2. Right-click and select **Format Cells...**.
3. Under the **Numbers** tab, find the **Language** dropdown.
4. Select a locale that uses the comma (e.g., **French**) and click **OK**.