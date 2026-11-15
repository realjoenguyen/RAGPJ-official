### Method 1: Direct Variable Assignment in the Calculator Tab

1. **Identify the figure parameters:**
   * Observe the active equation in the **&Functions** dock on the right: `x^2/16+y^2/9=1`.
   * This is a standard ellipse $\frac{x^2}{a^2} + \frac{y^2}{b^2} = 1$ with semi-axes $a = \sqrt{16} = 4$ and $b = \sqrt{9} = 3$.
   * The formula for the area of an ellipse is $\text{Area} = \pi \cdot a \cdot b = 4 \times 3 \times \pi = 12\pi$.

2. **Switch to the Calculator view:**
   * Click on the **Calculator** tab located at the top-left tab bar (next to **2D Graph**).

3. **Compute and assign the variable:**
   * Click inside the text input bar at the bottom of the Calculator view.
   * Type the assignment expression:
     ```text
     area := 12 * pi
     ```
     *(Alternatively: `area := 4 * 3 * pi`)*
   * Press **Enter** on your keyboard.
   * The variable `area` will be computed (approximately `37.6991`) and saved into the session's variable list displayed in the right panel.

---

### Method 2: Step-by-Step Parameter Definition in the Calculator Tab

1. **Switch to the Calculator view:**
   * Click the **Calculator** tab in the tab bar at the top of the window.

2. **Define the semi-axes variables:**
   * In the bottom input bar, define the horizontal semi-axis:
     ```text
     a := 4
     ```
     Press **Enter**.
   * Next, define the vertical semi-axis:
     ```text
     b := 3
     ```
     Press **Enter**.

3. **Compute the area:**
   * In the bottom input bar, calculate and store the area:
     ```text
     area := pi * a * b
     ```
   * Press **Enter**.
   * Verify that `area` appears under the variable list on the right pane.
