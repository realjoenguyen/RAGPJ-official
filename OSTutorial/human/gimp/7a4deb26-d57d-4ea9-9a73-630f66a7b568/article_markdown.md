Here is a precise, step-by-step workflow designed for a GUI automation agent (e.g., using accessibility APIs, PyAutoGUI, or Sikuli) to reduce image brightness in GIMP 2.10+.
Target Workflow: Brightness-Contrast Adjustment
Prerequisites:
* Application: GIMP (GNU Image Manipulation Program) is open.
* Context: An image file is loaded and the target layer is active (selected).
Step 1: Navigate to Tool
* Action: Click Menu Bar item Colors.
* Target: Select Menu Item Brightness-Contrast....
* Verification: Wait for modal dialog titled "Brightness-Contrast" to appear.
Step 2: Locate Control
* Target Element: Slider or Input Field labeled "Brightness".
* Current State: Default value is 0. Range is -127 to 127.
Step 3: Execute Adjustment
* Action: Decrement value (Set to negative integer).
* Recommended Value: -30 to -50 (for visible toning down without crushing blacks).
* Agent Logic:
* Method A (Text Entry): Focus text field -> Clear text -> Type -40 -> Press Enter.
   * Method B (Slider): Click and drag handle to the left.
Step 4: Confirm Action
* Target Element: Button labeled "OK".
* Action: Click.
* Verification: Dialog closes; image canvas updates.
------------------------------
Alternative Workflow: Exposure (High Fidelity)
If the agent requires a more photo-realistic darkening that preserves highlight detail:
   1. Menu Path: Colors > Exposure...
   2. Target Control: Slider labeled "Exposure".
   3. Action: Decrement value (Range is typically 0.0 to negative).
   * Set Value: -1.0 (stops) to significantly tone down brightness.
   4. Commit: Click "OK".
Developer Note: GIMP dialogs often remember the last used position. Ensure your agent verifies the window focus if multiple dialogs (like Layers or Tool Options) are floating.
