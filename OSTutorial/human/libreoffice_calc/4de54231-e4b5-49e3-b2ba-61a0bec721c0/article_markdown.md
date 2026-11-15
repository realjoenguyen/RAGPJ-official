# Fill Data and Concatenate with Headers in LibreOffice Calc
Follow these detailed steps to complete the calculations and create a formatted "Combined Data" column.
### 1. Fill Remaining Rows for Columns B and D
1.  In cell **B2**, ensure the acceleration formula is present.
2.  In cell **D2**, ensure the force formula (e.g., mass × acceleration) is present.
3.  Select cells **B2** and **D2** simultaneously.
4.  Double-click the **Fill Handle** (the small black square at the bottom-right corner of the selection) to fill all rows in Columns B and D.
---
### 2. Set Up the "Combined Data" Column
1.  Go to cell **E1** and type the header `Combined Data`.
2.  Select cell **E2** and enter the following formula to concatenate the headers and cell values with 2 decimal digits:
    ```text
    =$A$1 & ": " & TEXT(A2,"0.00") & ", " & $B$1 & ": " & TEXT(B2,"0.00") & ", " & $C$1 & ": " & TEXT(C2,"0.00") & ", " & $D$1 & ": " & TEXT(D2,"0.00")
    ```
    * **$A$1, $B$1, etc.**: Absolute references to the header labels in the first row.
    * **TEXT(cell, "0.00")**: Formats the numeric values to exactly two decimal places.
    * **&**: Joins the text strings and cell references together.
---
### 3. Fill the Combined Data Column
1.  Press **Enter** to apply the formula to cell **E2**.
2.  Select cell **E2**.
3.  Click and drag the **Fill Handle** down to the last row of your data.
---
### 4. Adjust Column Width
1.  Move your cursor to the border between Column **E** and Column **F** in the header row.
2.  Double-click the border to **AutoFit** the column width so the concatenated text is fully visible.