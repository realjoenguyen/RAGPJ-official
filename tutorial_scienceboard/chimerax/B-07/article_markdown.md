### Method 1: Command Line (Recommended)

1. In the ChimeraX window, click the **Command** input box located at the bottom of the window.
2. Enter the following command:
   ```text
   addh hbond false
   ```
   *(Alternatively, specify the model ID directly: `addh #1 hbond false`)*
3. Press **Enter** to execute the command.
4. Verify in the **Log** panel that hydrogens have been added without hydrogen bond optimization (steric geometry only), and confirm that hydrogen atoms are now visible on model `4r0u`.

---

### Method 2: Graphical User Interface (GUI)

1. In the top menu bar of ChimeraX, click on **Tools**.
2. Move your cursor over **Structure Editing** and select **Add Hydrogens...** (or **AddH**).
3. In the dialog that appears:
   - Ensure model **4r0u** (ID 1) is selected.
   - Under the method options, choose **Steric only** (or ensure **also consider H-bonds** is unselected/disabled).
4. Click **OK** to apply the changes and add the hydrogens.
