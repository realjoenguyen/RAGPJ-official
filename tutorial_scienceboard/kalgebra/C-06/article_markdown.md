### Method 1: Direct Formula Assignment in the Calculator Input Bar (Recommended)

1. Click on the input text field at the bottom of the active **Calculator** tab in KAlgebra (where the cursor is currently blinking).
2. Type the following expression to define variable `p` using the distance formula between two parallel planes $d = \frac{|D_2 - D_1|}{\sqrt{A^2 + B^2 + C^2}}$:
   ```text
   p := abs(6 - (-1)) / (3^2 + 4^2 + 5^2)^0.5
   ```
   *(Alternatively, using simplified values: `p := 7 / (50^0.5)`)*
3. Press **Enter**.
4. Verify that the calculation executes in the main console display and that `p` appears in the **Variables** list on the right pane with a value of approximately `0.989949`.

---

### Method 2: Assignment Using the `root` Built-in Function

1. Click inside the input field at the bottom of the **Calculator** tab.
2. Enter the definition utilizing KAlgebra's built-in `root` function:
   ```text
   p := abs(6 - (-1)) / root(3^2 + 4^2 + 5^2, 2)
   ```
   *(Alternatively: `p := 7 / root(50, 2)`)*
3. Press **Enter** to evaluate and assign the value to `p`.
4. Confirm that the variable `p` is recorded in the **Variables** panel.

---

### Method 3: Step-by-Step Intermediate Variable Evaluation

1. Click the input bar at the bottom of the **Calculator** tab.
2. Calculate the distance between the constant offsets:
   ```text
   d_diff := abs(6 - (-1))
   ```
   Press **Enter**.
3. Calculate the normal vector magnitude:
   ```text
   norm := (3^2 + 4^2 + 5^2)^0.5
   ```
   Press **Enter**.
4. Compute and store the final distance in `p`:
   ```text
   p := d_diff / norm
   ```
   Press **Enter**.
5. Check the **Variables** panel to confirm `p` is stored with its computed value.
