### Method 1: Restore via the Trash GUI (Recommended)

1. **Open Trash**:
   - Click the **Trash** icon located at the bottom of the Ubuntu Dock on the left side of the screen.
   - *(Alternative)*: Click the **Files** icon on the dock, then select **Trash** from the sidebar on the left.

2. **Locate the File**:
   - Look for the file named `poster_party_night.webp` (or displaying the party night poster preview) in the Trash folder.

3. **Restore the File**:
   - **Option A**: Right-click `poster_party_night.webp` and select **Restore From Trash** from the context menu.
   - **Option B**: Click `poster_party_night.webp` once to select it, then click the **Restore From Trash** button in the bar across the top of the file view.

4. The file will immediately be restored to its original location on the **Desktop**.

---

### Method 2: Restore via Terminal

1. Press `Ctrl` + `Alt` + `T` to open a **Terminal** window.
2. Run the following command to restore the file to its original location using the GIO tool:
   ```bash
   gio trash --restore trash:///poster_party_night.webp
   ```
   *(Alternative if using standard shell move)*:
   ```bash
   mv ~/.local/share/Trash/files/poster_party_night.webp ~/Desktop/
   ```
