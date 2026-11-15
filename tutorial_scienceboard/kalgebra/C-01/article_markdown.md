### Method 1: Direct Assignment in the Calculator Console (Recommended)

1. Click inside the text input box located at the bottom of the KAlgebra window (in the active **Calculator** tab).
2. Enter the variable assignment using the change-of-base formula:
   ```text
   p := log(3) / log(2)
   ```
   *(Alternatively, using natural logarithms: `p := ln(3) / ln(2)`)*
3. Press **Enter**.
4. Observe the calculation output displayed in the main pane and verify that `p` appears with the calculated value (approximately `1.58496`) in the **&Variables** panel on the right.

---

### Method 2: Evaluation Followed by Assignment via `ans`

1. Click inside the text input box at the bottom of the **Calculator** tab.
2. Calculate the logarithm value first by entering:
   ```text
   log(3) / log(2)
   ```
3. Press **Enter** to evaluate the expression.
4. Assign the resulting value to variable `p` by entering:
   ```text
   p := ans
   ```
5. Press **Enter**.
6. Verify in the **&Variables** panel on the right that the variable `p` is stored with the resulting value.
