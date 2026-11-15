Step 1: Create the Header and Formula
   1. Click cell C1 and type Period Rate (%).
   2. In cell C2, type the formula =A2/B2 and press Enter.
   3. Click the fill handle (the small square in the bottom-right corner of cell C2) and drag it down to cell C24.
Step 2: Format as Number Type
   1. Select cells C2 through C24.
   2. Right-click the selection and select Format Cells....
   3. Under the Numbers tab, ensure the Category is set to Number.
   4. Click OK.
Step 3: Highlight the Highest Result
   1. With cells C2:C24 still selected, go to the top menu and select Format > Conditional > Condition....
   2. Under Condition 1, set the first dropdown to Cell value is and the second dropdown to equal to.
   3. In the text box to the right, type MAX($C$2:$C$24).
   4. In the Apply Style dropdown, select New Style....
   5. In the Style window, go to the Font Effects tab.
   6. Click the Font color dropdown and select Custom Color.
   7. Enter the hex code #00ff00 and click OK.
   8. Click OK again to close the style window, then OK once more to apply the conditional formatting.