Step 1: Adjust Column Width (if needed)
   1. Hover your mouse between the headers for Column B and Column C until the cursor changes to a double arrow.
   2. Double-click to automatically expand the column so all "Date of Birth" values (currently showing as ###) are visible.
Step 2: Calculate Age
   1. Click in cell C2 (under the "Age" header).
   2. Type the following formula to calculate the age based on today's date:
   =YEARFRAC(B2; TODAY(); 1)
   3. Press Enter.
Step 3: Format and Fill
   1. Right-click cell C2 and select Format Cells....
   2. Under the Numbers tab, ensure the Category is set to Number and set Decimal places to 0.
   3. Click OK.
   4. Click the small black square in the bottom-right corner of cell C2 (the fill handle) and drag it down to cell C28 to calculate the ages for all employees.