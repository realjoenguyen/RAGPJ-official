# Add Profit Column and Calculate Weekly Profit
Follow these detailed steps to insert a new column and calculate the profit by subtracting COGS from Sales.
### 1. Insert the "Profit" Column
1. Identify the column letter for **COGS** (e.g., Column **C**).
2. Right-click the header of the column immediately to the right of 'COGS' (e.g., Column **D**) and select **Insert Columns After**.
3. In cell **D1** (or the header cell of your new column), type `Profit`.
### 2. Enter the Profit Formula
Assuming **Sales** is in Column **B**, **COGS** is in Column **C**, and your data starts on Row **2**:
1. Select cell **D2**.
2. Type the following formula:
   `=B2-C2`
3. Press **Enter**.
### 3. Fill the Column
1. Click on cell **D2** to select it.
2. Locate the small black square at the bottom-right corner of the cell (the **Fill Handle**).
3. Double-click the Fill Handle, or click and drag it down to the last row of your sales data. Calc will automatically calculate the profit for every week.