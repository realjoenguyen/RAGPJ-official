### Method 1: Interactive Development in Visual Studio Code via Lean Infoview

1. Wait for the Lean 4 language server to finish initializing (the notification in the bottom right corner showing `Checking Lean version` will complete, or you can dismiss it).
2. Open the Lean Infoview panel by pressing `Ctrl+Shift+Enter` (or by clicking the **Lean 4: Open Infoview** icon in the editor tab bar in the upper right) to display the interactive tactic state.
3. In the open `Basic.lean` file, place the cursor on line 6 at the `sorry` tactic to view the goal state in the Infoview:
   ```lean
   ⊢ ∃ N : Bundled L.Structure, Nonempty (M₁ ↪ₑ[L] N) ∧ Nonempty (M₂ ↪ₑ[L] N)
   ```
4. Replace `sorry` with the proof steps:
   - Construct the joint elementary diagram theory over the language expanded with constants from both $M_1$ and $M_2$.
   - Use the hypothesis `h : M₁ ≅[L] M₂` together with the Compactness Theorem (`FirstOrder.Language.Theory.isSatisfiable_iff_isFinitelySatisfiable`) to prove satisfiability of the combined theory.
   - Obtain a model `N` satisfying the joint theory and use `ElementaryEmbedding.ofModelsElementaryDiagram` to construct elementary embeddings from both $M_1$ and $M_2$ into `N`.
   - Bundle the resulting structure into `Bundled L.Structure` and supply the witnesses to close the goal.
5. Check the Lean Infoview to verify that the tactic state shows `No goals` and open the Problems panel (`Ctrl+Shift+M`) to confirm there are no unresolved type errors or `declaration uses 'sorry'` warnings.
6. Save the file by pressing `Ctrl+S`.

---

### Alternative Method: Direct File Editing and Verification via the Integrated Terminal

1. Open the integrated terminal in VS Code by pressing `Ctrl+` ` ` (backtick).
2. In `Basic.lean`, replace the `sorry` block with the proof term/tactics establishing the common elementary extension.
3. Save the file with `Ctrl+S`.
4. In the terminal, verify the build and ensure no warnings remain by running:
   ```bash
   lake build
   ```
