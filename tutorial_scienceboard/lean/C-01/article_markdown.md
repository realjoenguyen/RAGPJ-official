### Method 1: Direct Proof via `IsEmbedding.metrizableSpace` (Recommended)

1. In Visual Studio Code, ensure `Sci/Basic.lean` is open in the editor (visible in the tab bar).
2. Navigate to line 6, which currently contains `sorry`.
3. Select and delete `sorry`.
4. Replace `sorry` with the following proof steps (maintaining two-space indentation):
   ```lean
     haveI := h₂
     exact h₁.symm.isEmbedding.metrizableSpace
   ```
   *(Note: `haveI := h₂` introduces the hypothesis `h₂` into Lean's typeclass synthesis cache, allowing `h₁.symm.isEmbedding.metrizableSpace` to infer that the target space `X` of the reverse homeomorphism `h₁.symm` is metrizable).*

   *Alternative formulation in a single expression:*
   ```lean
     exact let _ := h₂; h₁.symm.isEmbedding.metrizableSpace
   ```
5. Save the file by pressing `Ctrl + S`.
6. Look at the bottom-right corner and the Lean Infoview panel (toggleable via `Ctrl + Alt + Enter`) to confirm that the file compiles with no diagnostics or errors (`No info found` or `Goals accomplished`).

---

### Method 2: Interactive Discovery via `exact?`

1. In the editor, navigate to line 6 in `Sci/Basic.lean`.
2. Replace `sorry` with:
   ```lean
     haveI := h₂
     exact?
   ```
3. Open or focus the Lean Infoview panel on the right (press `Ctrl + Shift + P`, type `Lean 4: Show Infoview`, and press `Enter`).
4. Wait a few seconds for the `exact?` tactic to search the imported `Mathlib` library.
5. In the Infoview, look for the suggested `Try this: ...` line (e.g., `exact h₁.symm.isEmbedding.metrizableSpace` or `exact Topology.IsEmbedding.metrizableSpace h₁.symm.isEmbedding`).
6. Click the suggestion in the Infoview or manually replace `exact?` with the proposed `exact` statement.
7. Save the file with `Ctrl + S`.

---

### Method 3: Term-Mode Definition (Bypassing Tactic Mode)

1. In `Sci/Basic.lean`, locate line 5 and line 6:
   ```lean
   theorem TP_1 [TopologicalSpace X] [TopologicalSpace Y] (h₁ : X ≃ₜ Y) (h₂ : MetrizableSpace X) : MetrizableSpace Y := by
     sorry
   ```
2. Replace `:= by` on line 5 and `sorry` on line 6 with:
   ```lean
   :=
     let _ := h₂
     h₁.symm.isEmbedding.metrizableSpace
   ```
3. Save the file by pressing `Ctrl + S`.
4. Verify in the Lean Infoview or Status Bar that the theorem is accepted without warnings or errors.
