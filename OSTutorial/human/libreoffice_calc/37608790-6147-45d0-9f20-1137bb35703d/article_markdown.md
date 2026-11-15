Step 1: Extract the First Name
   1. Click in cell B2.
   2. Type the following formula to extract the first word:
   =LEFT(A2; SEARCH(" "; A2) - 1)
   3. Press Enter.
   4. Click the fill handle (the small square in the bottom-right corner of cell B2) and drag it down to cell B22.
Step 2: Extract the Last Name
   1. Click in cell C2.
   2. Type the following formula to extract the second word:
   =MID(A2; SEARCH(" "; A2) + 1; SEARCH(" "; A2; SEARCH(" "; A2) + 1) - SEARCH(" "; A2) - 1)
   3. Press Enter.
   4. Click the fill handle of cell C2 and drag it down to cell C22.
Step 3: Extract the Rank
   1. Click in cell D2.
   2. Type the following formula to extract everything after the second space:
   =RIGHT(A2; LEN(A2) - SEARCH(" "; A2; SEARCH(" "; A2) + 1))
   3. Press Enter.
   4. Click the fill handle of cell D2 and drag it down to cell D22.