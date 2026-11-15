### Method 1: Using the Graphical User Interface (Most Effective)

1. In the top menu bar of Celestia, click on **Time**.
2. Click on **Set Time...** from the dropdown menu to open the **Set Simulation Time** dialog box.
3. Locate the **Julian Date** (or **Julian Day**) input field.
4. Clear the existing value in the **Julian Date** field and enter `2400000`.
5. Click **OK** (or press <kbd>Enter</kbd>) to confirm and apply the change.

---

### Method 2: Using a Celestia Script (.cel)

1. Open a text editor or terminal and create a file named `set_jd.cel` with the following content:
   ```cel
   time { jd 2400000 }
   ```
2. Save the file to your home or working directory.
3. In the Celestia window, click on **File** in the menu bar.
4. Select **Open Script...** (or press <kbd>Ctrl</kbd> + <kbd>O</kbd> / select script file filter).
5. Select the created `set_jd.cel` file and click **Open** to execute the script and update the simulation time.
