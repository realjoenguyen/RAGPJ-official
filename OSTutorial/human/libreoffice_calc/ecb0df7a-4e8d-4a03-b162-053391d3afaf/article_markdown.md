# Create Data Validation Drop-Down List in LibreOffice Calc
To restrict input in the "Pass/Fail/Held" column to specific options using a drop-down menu, follow these detailed steps.
### 1. Select the Data Range
1.  Highlight the cells in the **Pass/Fail/Held** column where you want the drop-down menu to appear: `D2:D29`.
### 2. Access the Validity Menu
1.  Go to the top menu bar and select **Data**.
2.  Select **Validity...** from the dropdown menu.
### 3. Configure the List Criteria
1.  In the **Validity** dialog, click on the **Criteria** tab.
2.  Under the **Allow** dropdown menu, select **List**.
3.  In the **Entries** box, type the following options, pressing **Enter** after each one:
    * `Pass`
    * `Fail`
    * `Held`
4.  Ensure the checkbox for **Show selection list** is checked.
5.  Ensure the checkbox for **Sort entries ascendingly** is unchecked if you want to maintain the specific order you typed.
### 4. Configure Error Alerts
1.  Click on the **Error Alert** tab in the same dialog box.
2.  Check the box for **Show error message when invalid values are entered**.
3.  Set the **Action** to **Stop**. This prevents any text other than "Pass", "Fail", or "Held" from being entered into the cells.
4.  Click **OK**.
### 5. Using the Drop-Down Menu
1.  Click on any cell within the selected range in the **Pass/Fail/Held** column.
2.  Click the small **arrow icon** that appears on the right side of the cell.
3.  Select the desired status from the list.