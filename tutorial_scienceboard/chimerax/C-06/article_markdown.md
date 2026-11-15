### Method 1: Using the ChimeraX Command Line (Most Direct & Effective)

1. Click inside the **Command:** input field at the bottom of the ChimeraX window.
2. Execute the following command to measure the distance directly between the two atoms named `CD`:
   ```text
   distance @CD
   ```
   *(Alternative explicit command)*: If you want to identify and specify the exact residue numbers first:
   - Type `info atoms @CD` and press **Enter** to print the full atom specifiers (e.g., `#1/A:3@CD` and `#1/A:4@CD`) in the **Log** panel.
   - Run:
     ```text
     distance /A:3@CD /A:4@CD
     ```
3. Locate the result:
   - Look at the **Log** panel in the upper portion of the ChimeraX window; the measured distance will be printed in Ångströms (Å).
   - Alternatively, observe the 3D graphics display where a dashed pseudobond line appears between the two atoms labeled with the distance.
4. Note the pure numerical distance rounded to two decimal places, appended with `Å` (e.g., `X.XX Å`).

---

### Method 2: Using Atom Selection and the Distances Tool (GUI)

1. Select both atoms named `CD` by entering the following command into the **Command:** box:
   ```text
   select @CD
   ```
   *(Or interactively)*: In the graphics window, hold **Ctrl** and left-click the first CD atom, then hold **Ctrl + Shift** and left-click the second CD atom to select both (highlighted with green outlines).
2. From the top menu bar, navigate to **Tools** > **Structure Analysis** > **Distances**.
3. In the **Structure Measurements / Distances** panel that appears, click the **Create** button.
4. Read the measured distance value shown in the table under the **Distance (Å)** column or from the output message in the **Log** panel.
5. Format the value to two decimal places followed by `Å`.

---

### Method 3: Using ChimeraX Python Scripting

1. In the **Command:** input field, calculate and print the Euclidean distance between the two coordinates directly using Python:
   ```text
   python a = session.models[0].atoms.filter(session.models[0].atoms.names == 'CD'); print(f"{((a[0].coord - a[1].coord).length):.2f} Å")
   ```
2. Read the formatted output printed directly in the **Log** panel.
