### Method 1: Replace Expression in the 3D Graph Input Bar

1. Click on the text input field at the bottom of the **KAlgebra** window (currently displaying `(x, y)->sin(x)^2+cos(y)^2-1/(x^2*y^2)`).
2. Select all text by pressing **Ctrl + A**, then delete it with **Backspace** or **Delete**.
3. Type the following function definition:
   ```text
   (x, y)->sin(x^2) + sin(y^2) - e^(sin(x) + sin(y))
   ```
   *(Note: KAlgebra's built-in exponential function `exp(...)` can also be used: `(x, y)->sin(x^2) + sin(y^2) - exp(sin(x) + sin(y))`)*.
4. Press **Enter** to evaluate and render the new 3D surface on the viewport.

---

### Method 2: Edit Expression Body Retaining the Lambda Prefix

1. Click inside the text input box at the bottom, immediately after `(x, y)->`.
2. Use **Shift + End** (or highlight with the mouse) to select everything to the right of `(x, y)->` (i.e., `sin(x)^2+cos(y)^2-1/(x^2*y^2)`), and press **Backspace**.
3. Type the expression:
   ```text
   sin(x^2) + sin(y^2) - e^(sin(x) + sin(y))
   ```
   *(or `sin(x^2) + sin(y^2) - exp(sin(x) + sin(y))`)*, resulting in the complete line:
   ```text
   (x, y)->sin(x^2) + sin(y^2) - e^(sin(x) + sin(y))
   ```
4. Press **Enter** to update the 3D plot.
