### Method 1: Using the Built-in `sum` Function Directly (Recommended)

1. Click on the text input field at the bottom of the KAlgebra window (under the main display area in the **Calculator** tab).
2. Type the following expression to define `p` as the summation of the first 20 harmonic terms:
   ```text
   p := sum(1/n : n=1..20)
   ```
3. Press **Enter** on the keyboard.
4. Verify that the calculation is displayed in the main console and that the variable `p` appears in the **Variables** list on the right panel with its computed value (approximately `3.59774`).

---

### Method 2: Calculating the Sum First, Then Assigning via `ans`

1. Click on the text input field at the bottom of the KAlgebra window.
2. Enter the summation expression:
   ```text
   sum(1/n : n=1..20)
   ```
3. Press **Enter** to evaluate the sum.
4. In the same input field, assign the result stored in the automatic `ans` variable to `p`:
   ```text
   p := ans
   ```
5. Press **Enter**.
6. Verify that `p` is created and listed under **Variables** on the right panel.

---

### Method 3: Explicit Term Addition

1. Click on the text input field at the bottom of the KAlgebra window.
2. Enter the explicit sum of the first 20 terms:
   ```text
   p := 1 + 1/2 + 1/3 + 1/4 + 1/5 + 1/6 + 1/7 + 1/8 + 1/9 + 1/10 + 1/11 + 1/12 + 1/13 + 1/14 + 1/15 + 1/16 + 1/17 + 1/18 + 1/19 + 1/20
   ```
3. Press **Enter**.
4. Verify that `p` is listed in the **Variables** panel.
