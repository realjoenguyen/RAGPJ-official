### Method 1: Using the Visual Studio Code Editor (Primary Method)

1. Click on line 4 of the currently active file `Basic.lean` in Visual Studio Code to place the cursor on `sorry`.
2. Delete `sorry` and replace it with the formal proof:
   ```lean
     intro hn
     have hcard : 4 ≤ Fintype.card V := by
       rw [← h₁.1]
       exact hn
     haveI : Nonempty V := Fintype.card_pos_iff.mp (by omega)
     obtain ⟨v⟩ := ‹Nonempty V›
     obtain ⟨w, hw⟩ := h₂ v v
     have hpath : w.IsPath := hw.isPath
     cases w with
     | nil =>
       have hlen : [v].length = Fintype.card V := by
         rw [← hw.length_support]
         rfl
       omega
     | cons h rest =>
       have h_end : v ∈ rest.support := rest.endpoint_mem_support
       have h_dup : ¬ (v :: rest.support).Nodup := by
         intro hnd
         rw [List.nodup_cons] at hnd
         exact hnd.1 h_end
       exact False.elim (h_dup hpath)
   ```
3. Press `Ctrl + S` to save `Basic.lean`.
4. Open or check the Lean Infoview panel on the right (press `Ctrl + Shift + Enter` if the Infoview is not open) and place the cursor after the proof to verify that all goals are accomplished with no diagnostic errors or warnings.

---

### Method 2: Using the Integrated Terminal and Lake

1. Press ``Ctrl + ` `` to open the VS Code integrated terminal.
2. Update `Sci/Basic.lean` by replacing the `sorry` block with the proof script using an editor like `nano Sci/Basic.lean` or directly editing the file.
3. Save the file and run `lake build` in the terminal to verify that the project compiles cleanly with exit code 0.
