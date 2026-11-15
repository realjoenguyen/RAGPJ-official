### Method 1: Using Terminal (timedatectl)

1. Open the Terminal by pressing `Ctrl` + `Alt` + `T` (or click **Activities** at the top-left, type `Terminal`, and press `Enter`).
2. In the terminal window, run the following command to set the time zone to UTC+0:
   ```bash
   sudo timedatectl set-timezone Etc/UTC
   ```
   *(Alternatively, `sudo timedatectl set-timezone UTC` can also be used).*
3. Enter your administrator password if prompted and press `Enter`.
4. Verify the updated time zone by running:
   ```bash
   timedatectl
   ```
   Confirm that `Time zone` shows `Etc/UTC (UTC, +0000)` or `UTC`.

---

### Method 2: Using the Graphical Settings (GUI)

1. Open the system menu by clicking the system status icons (network, volume, battery/power) in the top-right corner of the top bar.
2. Click **Settings**.
   *(Alternatively, click **Activities** in the top-left corner, type `Settings`, and click the **Settings** icon).*
3. In the left sidebar of the Settings window, scroll down and click **Date & Time**.
4. If the **Automatic Time Zone** option is turned on, click the toggle switch to turn it **Off**.
5. Click on the **Time Zone** entry.
6. In the pop-up window, click the search bar and type `UTC`.
7. Select the matching `UTC` / `Coordinated Universal Time` option from the search results.
8. Click the close button (`✕`) at the top right/left of the **Time Zone** pop-up window to confirm the selection.
