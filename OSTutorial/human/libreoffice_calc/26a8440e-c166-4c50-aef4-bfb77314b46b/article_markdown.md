Step 1: Set Up Sheet2
   1. Click the + (plus) icon at the bottom of the screen, next to the "Sheet1" tab, to create Sheet2.
   2. In cell A1 of Sheet2, type Month.
   3. In cell B1 of Sheet2, type Total.
Step 2: Link Month Names
   1. In cell A2 of Sheet2, type the formula =Sheet1.B1 and press Enter.
   2. Click cell A2, then click and drag the small square in the bottom-right corner (the fill handle) down to cell A7 to fill in Jan through Jun.
Step 3: Calculate Monthly Totals
   1. In cell B2 of Sheet2, type the formula =SUM(Sheet1.B2:Sheet1.B11) and press Enter.
   2. Click cell B2, then click and drag the fill handle down to cell B7 to calculate the totals for all months.