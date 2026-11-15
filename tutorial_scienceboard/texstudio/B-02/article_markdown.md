### Method 1: Primary Method

1. **Find the COSPAR ID in Celestia**:
   - In the **Celestial Browser** on the left side of the Celestia window, type `Gemini` into the **Filter** box and click **Refresh** (or check the **Spacecraft** box).
   - Alternatively, click anywhere in the Celestia 3D view, press **Enter**, type `Gemini 9A`, and press **Enter** to select the spacecraft.
   - Note the COSPAR ID displayed in the object information (the COSPAR ID is `1966-047A`).

2. **Switch to TeXstudio**:
   - Click the **TeXstudio** icon (purple square with "TeX") on the Ubuntu dock on the left, or press `Alt + Tab` to bring TeXstudio to the front.

3. **Check the BibTeX Citation Key**:
   - In TeXstudio, open `refs.bib` (click its tab if open, double-click it in the **Structure** panel on the left dock, or go to **File** > **Open** and select `refs.bib`).
   - Locate the entry for Celestia (e.g., `@misc{<citation_key>, ...}`) and note the exact `<citation_key>`.

4. **Update the Article in TeXstudio**:
   - Switch back to the `.tex` article tab in TeXstudio.
   - Press `Ctrl + F` to search for `????-????`.
   - Replace `????-????` with `1966-047A`.
   - In the `\cite{}` macro immediately following it, insert the citation key found in `refs.bib` (e.g., `\cite{celestia}`).
   - Save the document by pressing `Ctrl + S`.

---

### Method 2: Alternative Method (Using Autocomplete & Direct Search)

1. **Verify ID**: Look up Gemini 9A in Celestia by selecting **Navigation** > **Select Object...**, entering `Gemini 9A`, and reading the COSPAR ID (`1966-047A`).
2. **Switch to TeXstudio**: Click the TeXstudio icon on the dock.
3. **Edit Placeholders**:
   - In the LaTeX editor, replace `????-????` with `1966-047A`.
   - Place the cursor inside the braces of `\cite{}` right after it and press `Ctrl + Space` to trigger TeXstudio's autocomplete dropdown.
   - Select the Celestia citation key from the list and press `Enter`.
4. **Save**: Press `Ctrl + S` to save changes.
