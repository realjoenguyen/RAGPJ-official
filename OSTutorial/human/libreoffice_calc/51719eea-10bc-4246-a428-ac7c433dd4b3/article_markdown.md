Step 1: Calculate Revenue
   1. Click cell G1 in Sheet1 and type Revenue.
   2. In cell G2, type the following formula to pull the price from the "Retail Price" sheet and apply quantity and discount:
   =VLOOKUP(C2; 'Retail Price'.$A$2:$B$12; 2; 0) * E2 * (1 - F2)
   3. Press Enter.
   4. Click the fill handle (the small square in the bottom-right of cell G2) and drag it down to cell G36.
Step 2: Create the Pivot Table
   1. Select the entire data range from A1 to G36.
   2. Go to the top menu and select Insert > Pivot Table....
   3. In the "Select Source" dialog, ensure Current selection is chosen and click OK.
Step 3: Configure the Pivot Table
   1. In the Pivot Table Layout window:
   * Drag the Product field into the Row Fields area.
      * Drag the Revenue field into the Data Fields area.
   2. Click Source and Destination at the bottom.
   3. Under Destination, select - new sheet -.
   4. Click OK.
Step 4: Rename the Sheet
   1. Right-click the newly created sheet tab (usually named "Pivot Table_Sheet1_1") at the bottom of the screen.
   2. Select Rename Sheet....
   3. Type Sheet2 and click OK.