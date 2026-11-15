### Method 1: Direct Reduction Proof using `exact` (Recommended)

1. In Visual Studio Code, ensure the editor focus is inside `Sci/Basic.lean` where `theorem DM_4` is defined.
2. Highlight and delete `sorry` on line 4.
3. In place of `sorry`, enter the following proof:
   ```lean
     exact ⟨disjoin_manyOneReducible (h₁.1.trans OneOneReducible.disjoin_left.to_many_one)
         (h₂.1.trans OneOneReducible.disjoin_right.to_many_one),
       disjoin_manyOneReducible (h₁.2.trans OneOneReducible.disjoin_left.to_many_one)
         (h₂.2.trans OneOneReducible.disjoin_right.to_many_one)⟩
   ```
4. Save the file by pressing `Ctrl+S`.
5. Check the Lean Infoview panel on the right (or open it via the Lean icon in the top right / shortcut `Ctrl+Shift+Enter`) to verify that the proof compiles without errors and reports "No goals".

---

### Method 2: Step-by-Step Goal Decomposition via Tactics

1. In `Sci/Basic.lean`, replace `sorry` on line 4 with a tactic block that decomposes the equivalence hypotheses and splits the conjunction goal:
   ```lean
     rcases h₁ with ⟨h₁l, h₁r⟩
     rcases h₂ with ⟨h₂l, h₂r⟩
     refine ⟨?_, ?_⟩
     · exact disjoin_manyOneReducible (h₁l.trans OneOneReducible.disjoin_left.to_many_one)
         (h₂l.trans OneOneReducible.disjoin_right.to_many_one)
     · exact disjoin_manyOneReducible (h₁r.trans OneOneReducible.disjoin_left.to_many_one)
         (h₂r.trans OneOneReducible.disjoin_right.to_many_one)
   ```
2. Save the file with `Ctrl+S`.
3. Verify that both subgoals are resolved and no red diagnostic markers remain under `DM_4`.

---

### Method 3: Pure Term-Mode Proof (Replacing `by sorry`)

1. In `Sci/Basic.lean`, locate line 3 where the theorem header ends with `:= by`.
2. Replace `:= by` and line 4 (`sorry`) entirely with the term:
   ```lean
   := ⟨disjoin_manyOneReducible (h₁.1.trans OneOneReducible.disjoin_left.to_many_one)
         (h₂.1.trans OneOneReducible.disjoin_right.to_many_one),
       disjoin_manyOneReducible (h₁.2.trans OneOneReducible.disjoin_left.to_many_one)
         (h₂.2.trans OneOneReducible.disjoin_right.to_many_one)⟩
   ```
3. Press `Ctrl+S` to save and verify compilation.
