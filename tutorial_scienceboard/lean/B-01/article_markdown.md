### Method 1: Completing the Proof Directly in VS Code Editor (Recommended)

1. **Select the placeholder in the editor**:
   * In the open editor tab `Basic.lean`, locate line 4 containing `sorry`.
   * Click on line 4 and select or delete the word `sorry`.

2. **Replace `sorry` with the formal proof**:
   * Indent by 2 spaces and insert the following proof tactics:
     ```lean
       rcases Nat.isCoprime_iff.mp h₃ with rfl | hp
       · simp only [one_pow, pow_one]
         have h : 1 + (p - 1) = p := by
           have := h₁.one_lt
           omega
         rw [h]
         exact Int.modEq_zero_iff_dvd.mpr dvd_rfl
       · exact (h₁.ne_one hp).elim
     ```

   The complete theorem declaration in `Sci/Basic.lean` should read:
   ```lean
   import Mathlib

   theorem DM_1 {a p : ℕ} (h₁ : Nat.Prime p) (h₂ : Odd a) (h₃ : IsCoprime a p) : (a ^ (p - 1) + (p - 1) ^ a) ≡ 0 [ZMOD p] := by
     rcases Nat.isCoprime_iff.mp h₃ with rfl | hp
     · simp only [one_pow, pow_one]
       have h : 1 + (p - 1) = p := by
         have := h₁.one_lt
         omega
       rw [h]
       exact Int.modEq_zero_iff_dvd.mpr dvd_rfl
     · exact (h₁.ne_one hp).elim
   ```

3. **Save and verify**:
   * Press `Ctrl+S` to save `Basic.lean`.
   * Check the Lean Infoview on the right (or press `Ctrl+Shift+Enter` to toggle it) to confirm there are no diagnostic errors or red squiggly lines under the proof.

---

### Method 2: Updating via the Integrated Terminal

1. **Open the Integrated Terminal in VS Code**:
   * Press ``Ctrl+` `` (or navigate to top menu **Terminal** > **New Terminal**).

2. **Update `Sci/Basic.lean`**:
   * Run the following command in the terminal to replace the placeholder `sorry` with the valid proof:
     ```bash
     cat << 'EOF' > Sci/Basic.lean
     import Mathlib

     theorem DM_1 {a p : ℕ} (h₁ : Nat.Prime p) (h₂ : Odd a) (h₃ : IsCoprime a p) : (a ^ (p - 1) + (p - 1) ^ a) ≡ 0 [ZMOD p] := by
       rcases Nat.isCoprime_iff.mp h₃ with rfl | hp
       · simp only [one_pow, pow_one]
         have h : 1 + (p - 1) = p := by
           have := h₁.one_lt
           omega
         rw [h]
         exact Int.modEq_zero_iff_dvd.mpr dvd_rfl
       · exact (h₁.ne_one hp).elim
     EOF
     ```

3. **Verify the build**:
   * In the terminal, execute:
     ```bash
     lake build
     ```
   * Confirm that the build finishes successfully with code 0 and no errors.
