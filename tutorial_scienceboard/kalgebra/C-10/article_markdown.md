### Method 1: Direct Entry in 2D Graph (Recommended)

1. **Enter the composite expression:**
   - In the right-hand **&Functions** panel, click inside the function text input field at the top (currently highlighted in blue).
   - Enter the algebraic form of $(f \circ g)(x) = f(g(x))$:
     ```text
     1/((x^2 + 1) * exp(x) - 1) - ln((x^2 + 1) * exp(x) - 1)
     ```
     *(Alternatively, lambda syntax can also be used: `x -> 1/((x^2 + 1) * exp(x) - 1) - ln((x^2 + 1) * exp(x) - 1)`)*.

2. **Plot the function:**
   - Click the **OK** button (with the checkmark icon) located beneath the **Preview** area, or press **Enter**.
   - The curve for $f \circ g$ will be plotted on the main 2D coordinate plane.

---

### Method 2: Defining Functions in the Calculator and Plotting Composition

1. **Define $f(x)$ and $g(x)$ in the Calculator:**
   - Click the **Calculator** tab at the top-left of the application window.
   - Click into the input field at the bottom of the Calculator console.
   - Type the definition for $f(x)$ and press **Enter**:
     ```text
     f := x -> 1/x - ln(x)
     ```
   - Type the definition for $g(x)$ and press **Enter**:
     ```text
     g := x -> (x^2 + 1) * exp(x) - 1
     ```

2. **Plot the composite function in 2D Graph:**
   - Click the **2D Graph** tab at the top to return to the graph view.
   - If the input box is not visible, click the **+ Add** button at the bottom of the right-hand dock.
   - In the input field at the top of the **&Functions** panel, enter:
     ```text
     f(g(x))
     ```
     *(or `x -> f(g(x))`)*.
   - Click the **OK** button or press **Enter** to render the graph.
