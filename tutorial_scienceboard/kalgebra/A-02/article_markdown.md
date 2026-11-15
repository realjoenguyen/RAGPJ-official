### Method 1: Direct Entry in the 2D Graph Side Panel (Recommended)

1. In the open KAlgebra window, locate the **&Functions** dock panel on the right side (the **+ Add** tab at the bottom right is already selected by default).
2. Click inside the text input field located directly above the color dropdown bar.
3. Type the expression:
   ```text
   ln(x)^2
   ```
   *(Alternatively, `(ln(x))^2` or the explicit mapping `x->ln(x)^2` are also valid syntax).*
4. Click the **OK** button (with the checkmark icon) located below the graph preview area, or press **Enter**.
5. The function $y = \ln(x)^2$ will plot onto the main 2D coordinate grid.

---

### Method 2: Defining via the Calculator Tab and Plotting in 2D Graph

1. Click the **Calculator** tab in the top tab bar to switch to the console view.
2. Click the expression input bar at the bottom and enter:
   ```text
   f := x->ln(x)^2
   ```
   Press **Enter** to store the function in KAlgebra's variable scope.
3. Click the **2D Graph** tab in the top tab bar to return to the graph view.
4. In the right-hand **&Functions** panel, ensure the **+ Add** subtab is selected, then click the text input field at the top.
5. Type:
   ```text
   f(x)
   ```
6. Click the **OK** button or press **Enter** to render the curve on the 2D graph.
