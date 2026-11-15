# Fill Sequence Numbers in "No. #" Format in LibreOffice Calc
To fill the "Seq No." column with sequential numbers in the specific format **No. 1, No. 2, No. 3, etc.**, follow these detailed steps.
### 1. Identify the Column
1. Locate the column titled **Seq No.** (Column **B**).
2. Click on the first data cell under the header (cell **B2**).
### 2. Enter the Initial Pattern
To allow LibreOffice to recognize the sequence, enter the first two values:
1. In cell **B2**, type `No. 1` and press **Enter**.
2. In cell **B3**, type `No. 2` and press **Enter**.
### 3. Use the AutoFill Feature
1. Highlight both cells **B2** and **B3**.
2. Locate the **Fill Handle** (the small black square at the bottom-right corner of the selection).
3. Click and drag the Fill Handle down to cell **B31**. LibreOffice will automatically increment the number while maintaining the "No. " prefix.
### 4. Alternative Method (Formula)
If you have a very large dataset, you can use a formula to generate these automatically:
1. In cell **B2**, enter: `="No. " & ROW(B1)`
2. Drag the **Fill Handle** down. This formula uses the row number to generate the sequence.
---
### 5. Adjust Alignment (Optional)
If the numbers appear aligned to the left (as text) and you prefer them centered:
1. Highlight the filled range in the **Seq No.** column.
2. Click the **Align Center** icon in the formatting toolbar.