### Method 1: Using the Calculator Menu and Console Input (Recommended)

1. **Load the script:**
   - In the top menu bar of KAlgebra, click on **Calculator** and select **Load Script...**.
   - In the open file dialog, navigate to your home directory (`~`), select **`script.kal`**, and click **Open**.
   - Confirm that the script executes and the variable `a` is defined in the **Variables** pane on the right.

2. **Define vector `b`:**
   - Click inside the single-line input field at the bottom of the **Calculator** tab.
   - Type the following expression to define vector $b = (\sqrt{3}, 2)$:
     ```text
     b:=vector { root(3, 2), 2 }
     ```
     *(Alternatively, you can write `b:=vector { 3^0.5, 2 }`)*.
   - Press **Enter** to evaluate. Vector `b` will appear in the **Variables** list on the right.

3. **Calculate the inner product and store in `p`:**
   - In the input field at the bottom, type:
     ```text
     p:=scalarproduct(a, b)
     ```
   - Press **Enter** to execute.
   - The result of the inner product will be assigned to variable `p` and will appear in both the console history and the **Variables** pane.

---

### Method 2: Using Keyboard Shortcuts and Direct Expression Evaluation

1. **Load the script via shortcut:**
   - Press **Ctrl + L** to trigger the **Load Script...** dialog.
   - Type or browse to `~/script.kal` and press **Enter** (or click **Open**).

2. **Define `b` and compute `p` in consecutive commands:**
   - Click the input bar at the bottom.
   - Enter:
     ```text
     b:=vector { 3^0.5, 2 }
     ```
     and press **Enter**.
   - Enter:
     ```text
     p:=scalarproduct(a, b)
     ```
     and press **Enter**.
   - *(Optional single-step alternative)*: You can directly calculate and assign without persisting `b` separately:
     ```text
     p:=scalarproduct(a, vector { root(3, 2), 2 })
     ```
