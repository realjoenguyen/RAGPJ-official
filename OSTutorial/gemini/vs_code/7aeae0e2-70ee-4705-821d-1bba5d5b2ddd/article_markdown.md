### Method 1: Using the Python Interactive Window and Data Viewer (Most Effective)

1. **Run Current File in Interactive Window:**
   - Press `Ctrl+Shift+P` to open the Command Palette.
   - Type `Jupyter: Run Current File in Interactive Window` and press `Enter`.
   - Alternatively, right-click anywhere in the editor of `main.py` and select **Run Current File in Interactive Window** (or select all code with `Ctrl+A` and press `Shift+Enter`).

2. **Open the Variables Explorer:**
   - In the **Interactive Window** pane that appears, locate the top toolbar.
   - Click the **Variables** button (icon depicting `(x)` or a small table) to display the **Jupyter: Variables** view at the bottom of the window.

3. **Visualize Each NumPy Array:**
   - In the variables list, locate each NumPy array defined in the script (`X`, `idx`, `means`, and `confint`).
   - Click the **Show variable in data viewer** icon (the small table/grid icon) next to `X`.
   - Click the same icon next to `idx`.
   - Click the same icon next to `means`.
   - Click the same icon next to `confint`.
   - Each array will open in an interactive **Data Viewer** tab inside VS Code, allowing you to view and inspect all values, dimensions, and data types.

---

### Method 2: Using the Python Debugger and Data Viewer

1. **Set a Breakpoint:**
   - Click in the editor gutter to the left of line number `7` (the final line `confint = np.percentile(...)`) in `main.py` to place a red breakpoint marker.

2. **Start Debugging:**
   - Press `F5` (or go to top menu **Run** > **Start Debugging**).
   - If prompted to select a debug configuration, choose **Python Debugger** > **Python File**.
   - Execution will run until it pauses at line 7.
   - Step once past line 7 by pressing `F10` (or clicking the **Step Over** icon in the debug floating toolbar) so that all arrays (`X`, `idx`, `means`, and `confint`) are initialized in memory.

3. **Open the Run & Debug View:**
   - Open the Run & Debug sidebar by pressing `Ctrl+Shift+D` (or clicking the **Run and Debug** icon on the left Activity Bar).
   - Expand the **Variables** section, then expand **Locals**.

4. **Visualize Arrays in Data Viewer:**
   - Right-click the variable `X` and select **View Value in Data Viewer**.
   - Right-click the variable `idx` and select **View Value in Data Viewer**.
   - Right-click the variable `means` and select **View Value in Data Viewer**.
   - Right-click the variable `confint` and select **View Value in Data Viewer**.
   - The Data Viewer panels will open as tabs in the editor displaying each NumPy array's grid and contents.
