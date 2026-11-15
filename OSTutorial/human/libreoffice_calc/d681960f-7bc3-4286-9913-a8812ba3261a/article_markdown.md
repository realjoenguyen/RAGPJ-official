Step 1: Enter the Lookup Formula
   1. Click in cell F11 (the first cell under the "Message" header).
   2. Type the following formula to match the student's marks against the scale table:
   =VLOOKUP(E11; $D$2:$E$7; 2; 1)
   3. Press Enter.
Step 2: Fill the Column
   1. Click cell F11 again to select it.
   2. Hover your mouse over the small black square in the bottom-right corner of the cell (the fill handle).
   3. Click and drag that square down to cell F22 to assign grades to all students in the list.
Step 3: Verification
Ensure the formula uses absolute references (the $ symbols) for the scale table range $D$2:$E$7 to prevent the reference from shifting as you drag the formula down.