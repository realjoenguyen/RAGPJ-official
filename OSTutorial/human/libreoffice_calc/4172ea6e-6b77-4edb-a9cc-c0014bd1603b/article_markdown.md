# Calculate Maturity Date in LibreOffice Calc
Follow these detailed steps to calculate the maturity dates for loans based on the start date and the loan term.
### 1. Create the Header
1. Navigate to the first available empty column (Column **C**).
2. In cell **C1**, type the header: `Maturity Date`.
---
### 2. Enter the Maturity Formula
The loan term is expressed in days.
1. Select cell **C2**.
2. Enter the formula: `=A2+B2`
3. Press **Enter**.
---
### 3. Format as Date
If the result appears as a large integer (e.g., 46123), you must change the cell format:
1. Right-click cell **C2**.
2. Select **Format Cells...**.
3. Under the **Numbers** tab, select **Date** in the Category list.
4. Select your desired date format (e.g., MM/DD/YYYY).
5. Click **OK**.
---
### 4. Fill the Data Range
1. Click on cell **C2** to select it.
2. Locate the **Fill Handle** (the small black square at the bottom-right corner of the cell).
3. Double-click the Fill Handle, or click and drag it down to cell **C10**.