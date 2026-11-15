### Method 1: Using VS Code with the Lean 4 Extension and Infoview (Recommended)

1. **Activate the Lean Environment**:
   - Wait for the Lean 4 extension initialization message in the bottom-right corner (`Checking Lean version`) to finish activating.
   - If the Lean server does not start automatically, press `Ctrl+Shift+P`, type `Lean 4: Restart Server`, and press `Enter`.

2. **Open the Lean Infoview**:
   - In the top-right corner of the editor window for `Basic.lean`, click the **Lean Infoview** icon (the Lean logo button `∀`), or press `Ctrl+Shift+Enter`.
   - Ensure the Infoview panel opens to the side to display real-time proof goals and tactic states.

3. **Navigate to the Proof**:
   - Click inside the editor on line 6 of `Basic.lean` where `sorry` is located.
   - Observe the goal state in the Infoview:
     - Hypotheses: `h₁ : TendstoInMeasure μ f_ atTop f`, `h₂ : ∃ M : ℝ, ∀ x : Icc a b, |f x| < M`, and `h₃ : ContinuousOn g univ`.
     - Target: `TendstoInMeasure μ (fun n => g ∘ (f_ n)) atTop (g ∘ f)`.

4. **Construct and Replace the Proof**:
   - Highlight and remove `sorry`.
   - Enter the tactic sequence to prove the convergence in measure:
     - Use `rcases h₂ with ⟨M, hM⟩` to extract the bound $M$.
     - Convert `h₃` to global continuity using `continuousOn_univ.mp` if needed.
     - Unfold the definition of `TendstoInMeasure` using `rw [tendstoInMeasure_iff]` (or `intro ε hε`).
     - Utilize the compactness of the image under $f$ to establish uniform continuity of $g$ on a bounded interval, bounding the measure of the set $\{x \mid |g(f_n(x)) - g(f(x))| \ge \varepsilon\}$ by the measure where $|f_n(x) - f(x)|$ is large.
     - Apply hypothesis `h₁` to show this measure tends to 0.

5. **Verify and Save**:
   - Check the Infoview to confirm that it reports **Goals accomplished** with no residual errors or unresolved goals.
   - Open the Problems tab (`Ctrl+Shift+M`) to confirm there are no syntax or type errors.
   - Press `Ctrl+S` to save `Basic.lean`.

---

### Method 2: Editing via Terminal and Verifying with Lake

1. Press ``Ctrl+` `` (or navigate to **Terminal** > **New Terminal**) to open the integrated terminal in the workspace root (`sci`).
2. Edit `Sci/Basic.lean` using a terminal text editor (e.g., `nano Sci/Basic.lean`) or directly in the VS Code editor to replace `sorry` with the formal proof.
3. Save the file.
4. In the terminal, run `lake build` to compile the package and ensure that the theorem compiles cleanly without errors or warnings.
