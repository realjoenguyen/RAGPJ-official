### Method 1: Compare Numerically and Assign via Calculator Input (Recommended)

1. **Calculate $e^\pi$**:
   - Click in the text input bar at the bottom of the **Calculator** tab.
   - Type `e^pi` (or `e**pi`) and press **Enter**.
   - Note the resulting value (approximately `23.1407`).

2. **Calculate $\pi^e$**:
   - In the text input bar, type `pi^e` (or `pi**e`) and press **Enter**.
   - Note the resulting value (approximately `22.4592`).

3. **Compare and Assign to `p`**:
   - Comparing the two outputs shows that $e^\pi$ is greater than $\pi^e$.
   - In the input bar, type:
     ```text
     p := e^pi
     ```
   - Press **Enter**.
4. **Verify**:
   - Look at the **Variables** panel on the right side to confirm that `p` is listed with a value of approximately `23.1407`.

---

### Method 2: Logical Comparison and Assignment

1. **Evaluate the Comparison Directly**:
   - Click in the text input bar at the bottom of the window.
   - Type:
     ```text
     e^pi > pi^e
     ```
   - Press **Enter**.
   - The calculator will return `true` (or `1`), confirming that $e^\pi$ is larger.

2. **Store the Larger Value in `p`**:
   - Type:
     ```text
     p := e^pi
     ```
   - Press **Enter**.
3. **Verify**:
   - Check the **Variables** dock on the right to verify `p` appears with value `23.1407`.

---

### Method 3: Direct Computation Using `max`

1. **Evaluate and Store Automatically**:
   - Click in the text input bar at the bottom of the window.
   - Type:
     ```text
     p := max(e^pi, pi^e)
     ```
   - Press **Enter**.
2. **Verify**:
   - Check the **Variables** panel on the right to confirm `p` has been assigned the maximum value (`23.1407`).
