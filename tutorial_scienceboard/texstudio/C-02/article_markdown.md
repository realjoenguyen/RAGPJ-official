1. In TeXstudio, locate the text `\BinaryInfC{\(\Gamma \vdash \lambda x: A. M: \Pi x: M. B\)}` in the `(abst)` block.
2. In `\Pi x: M. B`, replace the letter `M` with `A` so the line reads `\BinaryInfC{\(\Gamma \vdash \lambda x: A. M: \Pi x: A. B\)}`.
3. Press `Ctrl+S` to save the document.

Alternative:
1. Press `Ctrl+R` to open the replace bar, enter `\Pi x: M. B` in the search field and `\Pi x: A. B` in the replace field, click Replace, and press `Ctrl+S`.
