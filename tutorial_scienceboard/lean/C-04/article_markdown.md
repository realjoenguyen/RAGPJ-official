### Method 1: Replace `sorry` with Proof in VS Code (Recommended)

1. **Wait for Lean 4 to initialize**:
   Wait until the notification in the bottom right corner (`[Activate Lean 4 Extension] Checking Lean version`) finishes checking and the Lean 4 language server is ready (the status bar indicator at the bottom right will show `Lean 4` without loading dots).

2. **Open the Lean Infoview (optional for feedback)**:
   Press `Ctrl+Alt+Enter` (or `Ctrl+Shift+Enter`) to open the Lean Infoview on the right side of the editor to monitor goal states and diagnostics.

3. **Navigate to `Basic.lean`**:
   In the editor, place your cursor at line 4 where `sorry` is located.

4. **Replace `sorry` with the proof**:
   Delete `sorry` on line 4 and replace lines 3–4 with the following code:
   ```lean
   theorem TP_4 [𝒯₁ : TopologicalSpace X] [𝒯₂ : TopologicalSpace X] (h : ∀ x : Set X, 𝒯₁.IsOpen x → 𝒯₂.IsOpen x) : (@T0Space X 𝒯₁ → @T0Space X 𝒯₂) ∧ (@T1Space X 𝒯₁ → @T1Space X 𝒯₂) := by
     constructor
     · intro hT0
       constructor
       intro x y hxy
       have h_cont : @Continuous X X 𝒯₂ 𝒯₁ id := continuous_def.2 (fun s hs => h s hs)
       exact @T0Space.t0 X 𝒯₁ hT0 x y (hxy.map h_cont)
     · intro hT1
       exact ⟨fun x => h {x}ᶜ (@T1Space.t1 X 𝒯₁ hT1 x)⟩
   ```

5. **Save the file**:
   Press `Ctrl+S` to save `Basic.lean`. Check that the Lean Infoview reports `No info` or `All goals completed` with no red error squiggles.

---

### Method 2: Proof Construction Using `t0Space_iff_exists_isOpen_xor_mem`

1. In `Basic.lean`, replace `sorry` on line 4 with:
   ```lean
     constructor
     · intro hT0
       rw [t0Space_iff_exists_isOpen_xor_mem] at * <;> try rw [t0Space_iff_exists_isOpen_xor'_mem] at *
       intro x y hne
       obtain ⟨U, hU, hxor⟩ := hT0 hne
       exact ⟨U, h U hU, hxor⟩
     · intro hT1
       exact ⟨fun x => h {x}ᶜ (@T1Space.t1 X 𝒯₁ hT1 x)⟩
   ```
2. Press `Ctrl+S` to save and verify compilation.

---

### Method 3: Terminal Verification via Lake

1. Open the integrated terminal in VS Code by pressing ``Ctrl+` `` (or go to **Terminal** > **New Terminal**).
2. Run `lake build` to compile the project and verify that `Basic.lean` builds cleanly with 0 errors.
