### Method 1: Add Both Curves Directly via the 2D Graph Panel (Recommended)

1. **Calculate the tangent line equation at $x = 1$:**
   * $f(x) = x^2 - \ln(x) - 1$
   * At $x = 1$: $f(1) = 1^2 - \ln(1) - 1 = 0$
   * Derivative: $f'(x) = 2x - \frac{1}{x} \implies f'(1) = 2(1) - \frac{1}{1} = 1$
   * Tangent line equation: $y - 0 = 1 \cdot (x - 1) \implies y = x - 1$

2. **Plot the function $f(x)$:**
   * In the right dock panel under **&Functions**, click the function text input field (currently highlighted in blue).
   * Type:
     ```text
     x^2 - ln(x) - 1
     ```
   * Press **Enter** or click the **OK** button located directly beneath the **Preview** graph.
   * The function curve will be added to the function list and plotted on the main 2D coordinate grid.

3. **Plot the tangent line:**
   * At the bottom of the right dock panel, click the **+ Add** tab if the panel switched to **List** view.
   * In the function text input field, type:
     ```text
     x - 1
     ```
   * Press **Enter** or click the **OK** button.
   * Both curves will now be plotted simultaneously on the 2D grid, showing the tangent line touching the curve at the point $(1, 0)$.

---

### Method 2: Plot Using Explicit Function Mapping Syntax (`x->...`)

1. **Enter the main function:**
   * Click the text input field under **&Functions** in the right dock.
   * Type the explicit mapping:
     ```text
     x->x^2 - ln(x) - 1
     ```
   * Press **Enter** or click **OK**.

2. **Enter the tangent line:**
   * Click the **+ Add** tab at the bottom right.
   * In the text input field, enter the linear equation using mapping notation:
     ```text
     x->x - 1
     ```
   * Press **Enter** or click **OK**.
