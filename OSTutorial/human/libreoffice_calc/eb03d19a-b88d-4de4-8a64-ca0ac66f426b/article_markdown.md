# Matrix Transposition in LibreOffice Calc
Transposing a table switches its rows and columns. In mathematical terms, if your original table is matrix $A$, the result will be the transpose matrix $A^T$. Follow these steps to transpose the data from range **B2:F5** to cell **B8**.
### 1. Copy the Source Data
1. Select the cell range **B2:F5**.
2. Press `Ctrl` + `C` to copy the data, or right-click the selection and choose **Copy**.
### 2. Select the Destination Cell
1. Click on cell **B8**. This will be the top-left anchor for the new transposed table.
---
### 3. Apply Paste Special with Transpose
1. Right-click cell **B8**.
2. Hover over **Paste Special** and select **Paste Special...** from the submenu (or press `Ctrl` + `Shift` + `V`).
3. In the **Paste Special** dialog box:
   * Under the **Selection** or **Operations** section, ensure all desired data types (Text, Numbers, Date & Time) are checked.
   * Under the **Options** section, check the box labeled **Transpose**.
4. Click **OK**.
---
### 4. Verify the Layout
The table previously spanning 4 rows and 5 columns (**B2:F5**) will now occupy 5 rows and 4 columns starting from **B8** (ending at **E12**).
* Original headers in **B2:F2** will now appear in the column **B8:B12**.
* Original row labels in **B2:B5** will now appear in the row **B8:E8**.
---
### Alternative Method (Dynamic Formula)
If you want the transposed table to update automatically when the original data changes:
1. Select cell **B8**.
2. Enter the following formula:
   `=TRANSPOSE(B2:F5)`
3. Press `Ctrl` + `Shift` + `Enter` (this is required to enter it as an **Array Formula**).