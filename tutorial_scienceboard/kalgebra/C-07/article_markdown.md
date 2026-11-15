### Method 1: Enter the Derivative Expression Directly (Recommended)

1. **Calculate the derivative:**
   $$\frac{d}{dx}\left[\ln(x + 1) + (x^2 - x)\right] = \frac{1}{x + 1} + 2x - 1$$

2. **Input the function into KAlgebra:**
   * In the **2D Graph** view, locate the **&Functions** dock panel on the right side.
   * Click inside the green function input bar at the top of the right panel.
   * Type the derivative expression:
     ```text
     1/(x + 1) + 2*x - 1
     ```

3. **Plot the function:**
   * Click the **OK** button located directly beneath the **Preview** area (or press **Enter**).
   * The graph of $f'(x)$ will appear on the coordinate plane.

---

### Method 2: Use KAlgebra's Built-in Symbolic Differentiation (`diff`)

1. **Input the differentiation operator:**
   * In the **2D Graph** tab, click inside the green function input bar in the **&Functions** panel on the right.
   * Enter KAlgebra’s derivative syntax using the `diff` operator:
     ```text
     (diff(ln(x + 1) + x^2 - x : x))(x)
     ```
     *(Alternatively: `x -> (diff(ln(x + 1) + (x^2 - x) : x))(x)`)*

2. **Plot the function:**
   * Click the **OK** button or press **Enter**.
   * KAlgebra will symbolically evaluate the derivative and display the plotted curve in the 2D graph view.

---

### Method 3: Define $f(x)$ in the Calculator Tab and Plot the Derivative

1. **Define the original function $f(x)$:**
   * Click the **Calculator** tab at the top-left of the application window.
   * In the input line at the bottom of the Calculator view, type:
     ```text
     f := x -> ln(x + 1) + (x^2 - x)
     ```
   * Press **Enter** to register the function in the session variables.

2. **Plot the derivative in 2D Graph:**
   * Return to the **2D Graph** tab.
   * In the **&Functions** panel on the right, click the green text input bar.
   * Type:
     ```text
     (diff(f(x) : x))(x)
     ```
   * Click the **OK** button or press **Enter**.
