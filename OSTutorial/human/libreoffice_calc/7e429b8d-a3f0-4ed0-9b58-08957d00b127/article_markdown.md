To complete the officer names in the second table based on the head office (branch) using the lookup table provided, follow these steps in LibreOffice Calc:
### 1. Identify the Data Ranges
* **Lookup Table:** This is located in the range `A1:B7`, where Column A contains the **Branch** and Column B contains the **Officer Name**.
* **Target Table:** This is located in the range `D1:F12`. Column D contains the **Area**, Column E contains the **HeadOffice** (the value to look up), and Column F is where the **Officer Name** needs to be populated.
### 2. Enter the VLOOKUP Formula
* Click on cell **F2** (the first empty cell in the Officer Name column of the target table).
* Type the following formula:
    `=VLOOKUP(E2, $A$2:$B$7, 2, 0)`
* Press **Enter**.
**Formula Breakdown:**
* `E2`: The search criterion (HeadOffice name).
* `$A$2:$B$7`: The absolute reference to the lookup table (the `$` signs ensure the range stays fixed when you drag the formula).
* `2`: The column index in the lookup table containing the name you want to retrieve.
* `0`: Ensures an exact match.
### 3. Populate the Remaining Rows
* Select cell **F2**.
* Click and hold the small black square (fill handle) at the bottom-right corner of the cell.
* Drag the fill handle down to cell **F12** to fill the entire column.
### 4. Finalize
* Verify that the names in column F correctly correspond to the HeadOffice listed in column E based on the original list in column A.
* Save the file by pressing `Ctrl + S`.