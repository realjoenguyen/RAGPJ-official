Step 1: Convert to Millions (Column B)
   1. In cell B3, type the formula: =ROUND(A3/1000000; 1) & " M"
   2. Press Enter.
   3. Click cell B3, then click and drag the small black square in the bottom-right corner (the fill handle) down to cell B9.
Step 2: Convert to Billions (Column C)
   1. In cell C3, type the formula: =ROUND(A3/1000000000; 1) & " B"
   2. Press Enter.
   3. Click cell C3, then use the fill handle to drag the formula down to cell C9.
------------------------------
Note: LibreOffice Calc uses the standard ROUND function which implements "round half up" logic for decimal rounding as requested.