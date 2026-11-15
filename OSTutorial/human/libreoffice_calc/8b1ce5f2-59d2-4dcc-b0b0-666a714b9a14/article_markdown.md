# Highlight Weekends in LibreOffice Calc
To automatically highlight Saturdays and Sundays in red within your calendar, follow these steps to apply conditional formatting.
### 1. Select the Calendar Range
1. Highlight all the cells that contain dates: `B3:F33`.
   * Row 2 contains month name headers (Jun, Jul, Aug, Sep, Oct) - do not include these.
   * The dates start in row 3 and go down to row 33.
2. Note the address of the **active cell** (the first cell you clicked, likely `B3`). You will need this for the formula.
### 2. Open Conditional Formatting
1. Go to the top menu and select **Format > Conditional > Condition...**.
### 3. Configure the Condition
In the **Conditional Formatting** dialog box:
1. Change the first dropdown menu from "Cell value" to **Formula is**.
2. In the formula box, enter the following:
   `WEEKDAY(B3, 2) > 5`
   * `B3` should match the top-left cell of your selected range.
   * The `2` argument tells Calc that the week starts on Monday, making Saturday (6) and Sunday (7) values greater than 5.
### 4. Set the Red Background Style
1. Under the **Apply Style** dropdown, select **New Style...**.
2. In the **Organizer** tab of the new window, name the style `Weekend_Red`.
3. Go to the **Background** tab.
4. Click the **Color** button and select **Red (#ff0000)**.
5. Click **OK** to close the Style window.
### 5. Apply the Formatting
1. Click **OK** in the main Conditional Formatting dialog.
2. All cells in your selected range that fall on a Saturday or Sunday will now have a red background.