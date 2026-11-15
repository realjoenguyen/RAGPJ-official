### Method 1: Direct Entry Using Absolute Value (Most Effective)

Because $f(x) = (x^2 - x)e^x - 1$ is defined for $x < 0$, an even extension $g(x)$ satisfying $g(-x) = g(x) = f(-|x|)$ for all $x$ is given by:
$$g(x) = (x^2 + |x|)e^{-|x|} - 1$$

1. In the **2D Graph** tab (currently active), click inside the text input box located at the top of the **&Functions** dock on the right (the field highlighted in green).
2. Enter the following expression:
   ```text
   (x^2 + abs(x)) * exp(-abs(x)) - 1
   ```
   *(Alternatively, using explicit variable binding: `x -> (x^2 + abs(x)) * exp(-abs(x)) - 1`)*
3. Verify that the input box retains a green background (indicating valid syntax) and that the curve appears in the **Preview** box below it.
4. Click the **OK** button (located below the preview thumbnail) or press **Enter**.
5. The even function $g(x)$ will be plotted on the main 2D coordinate grid.

---

### Method 2: Entry Using a Piecewise Definition

Because $g(x) = f(x) = (x^2 - x)e^x - 1$ for $x < 0$ and $g(x) = f(-x) = (x^2 + x)e^{-x} - 1$ for $x \ge 0$, you can plot it directly using KAlgebra's `piecewise` syntax.

1. In the **2D Graph** tab, click inside the input field at the top of the **&Functions** dock.
2. Enter the piecewise expression:
   ```text
   piecewise { x < 0 ? (x^2 - x) * exp(x) - 1, ? (x^2 + x) * exp(-x) - 1 }
   ```
3. Click the **OK** button or press **Enter** to render the curve.

---

### Method 3: Defining $g(x)$ via the Calculator Tab and Plotting

1. Click the **Calculator** tab in the tab bar at the top-left of the KAlgebra window.
2. Click into the input line at the bottom of the Calculator view.
3. Define the function $g$ by typing:
   ```text
   g := x -> (x^2 + abs(x)) * exp(-abs(x)) - 1
   ```
4. Press **Enter** to register the function definition (it will appear under the declared variables list on the right).
5. Switch back to the **2D Graph** tab.
6. In the **&Functions** pane on the right, ensure the **+ Add** mode is selected at the bottom.
7. Click the top input box and type:
   ```text
   g(x)
   ```
8. Click **OK** or press **Enter** to display the graph.
