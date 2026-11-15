### Method 1: Direct Expression Input in the 3D Graph View (Recommended)

1. Ensure you are on the **3D Graph** tab in KAlgebra (selected by default).
2. Click on the input text field located at the bottom of the window (just above the "Ready" status bar).
3. Enter the solved explicit equation of the plane ($z$ expressed in terms of $x$ and $y$):
   ```text
   3 - 3*x - 1.5*y
   ```
   *(Alternatively, enter `3*(1 - x - y/2)`)*
4. Press **Enter** to plot the plane.
5. *(Optional)* Click and drag inside the black 3D viewport with the mouse to rotate and view the plane intersecting the axes at $(1, 0, 0)$, $(0, 2, 0)$, and $(0, 0, 3)$.

---

### Method 2: Lambda Function Notation in the 3D Graph View

1. Ensure the **3D Graph** tab is selected.
2. Click the input bar at the bottom of the window.
3. Type the plane function using two-variable lambda syntax:
   ```text
   (x, y) -> 3 - 3*x - 1.5*y
   ```
4. Press **Enter** to render the plane in the 3D viewport.

---

### Method 3: Defining the Function in the Calculator Tab

1. Click on the **Calculator** tab in the top tab bar.
2. Click the input field at the bottom and define a function:
   ```text
   f := (x, y) -> 3 - 3*x - 1.5*y
   ```
3. Press **Enter** to evaluate and save the function to the session variables.
4. Switch back to the **3D Graph** tab by clicking **3D Graph** in the top tab bar.
5. In the bottom input bar, type:
   ```text
   f(x, y)
   ```
6. Press **Enter** to plot the plane.
