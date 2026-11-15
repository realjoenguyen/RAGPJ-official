## Debugging and Fixing the Tetris Rotation Crash
### 1. Identify the Error
* Open a terminal in the `/home/user/Desktop/tetris` directory.
* Run the application using the command: `python3 main.py`.
* Play the game and press the **Up Arrow** key repeatedly to rotate the blocks, especially near the boundaries of the play area, until the program crashes.
* Observe the **Traceback** in the terminal to identify the specific file and line number causing the crash. Note the exception type (likely an `IndexError` or `AttributeError`).
---
### 2. Analyze the Rotation Logic
* Open `tetris.py` and `block.py` in the editor.
* Locate the function responsible for block rotation (typically named `rotate` or handled within an `update` method triggered by the `UP` key).
* Check the logic that calculates the new coordinates of the block's segments after a rotation is applied.
---
### 3. Implement Boundary Checks
* Look for the section of code that validates if a rotation is "legal."
* Ensure there is a check to prevent blocks from rotating into a position where their coordinates are:
* Less than 0 (left boundary).
* Greater than or equal to the board width defined in `settings.py` (right boundary).
* Greater than or equal to the board height (bottom boundary).
* Ensure the code also checks if the new rotated position overlaps with existing blocks already locked on the grid.
---
### 4. Apply the Fix
* Modify the rotation method to "test" the rotation before finalizing it.
* If the test rotation results in a collision or out-of-bounds state, the code should either:
* **Revert** the rotation immediately.
* **Shift** the block (wall-kick) to a valid adjacent position.
* Save the changes to the affected `.py` files.
---
### 5. Verification
* Restart the game using `python3 main.py`.
* Attempt to rotate blocks against the left wall, right wall, and against other blocks.
* Confirm that the program no longer crashes and that invalid rotations are either blocked or corrected.