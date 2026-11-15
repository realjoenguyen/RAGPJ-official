1. Open TeXstudio (click Activities at the top-left, type `texstudio`, and press Enter), press Ctrl+O to open `/home/user/atelier/main.tex`, locate the line `\includegraphics[width=0.95\textwidth]{figs/lat.pdf}`, delete `lat.pdf`, and press Ctrl+Space to read the figure filename starting with `lat` from the auto-completion list (call it "the item found in step 1").
2. Press Enter (or type the item found in step 1) to insert the item found in step 1 so the path becomes `figs/` followed by the item found in step 1.
3. Press Ctrl+S to save the file.

Alternative:
1. In TeXstudio, open the file selection dialog via File > Open (Ctrl+O), navigate into `/home/user/atelier/figs`, change the file filter dropdown to All files (*), read the file name starting with `lat`, and click Cancel.
2. In `main.tex`, replace `lat.pdf` in `\includegraphics[width=0.95\textwidth]{figs/lat.pdf}` with the file name found in step 1, then press Ctrl+S.
