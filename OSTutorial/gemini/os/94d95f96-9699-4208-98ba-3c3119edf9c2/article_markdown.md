### Method 1: Install via Terminal using Snap (Recommended)

1. Open the Terminal by pressing **Ctrl + Alt + T**.
2. Run the following command to install the official Spotify Snap package:
   ```bash
   sudo snap install spotify
   ```
3. When prompted, type your user password and press **Enter**.
4. Wait for the download and installation to complete.
5. Once installed, launch Spotify by running:
   ```bash
   spotify
   ```
   *(Alternatively, open the Applications menu by pressing the **Super** (Windows) key or clicking the 9-dot icon in the dock, search for **Spotify**, and click the icon.)*

---

### Method 2: Install via Ubuntu Software (GUI)

1. Click on the **Ubuntu Software** icon on the dock (the orange shopping bag with the white "A").
2. Click the search icon (magnifying glass) in the top-left corner of the Ubuntu Software window.
3. Type `Spotify` into the search bar and press **Enter**.
4. Select **Spotify** from the search results.
5. Click the green **Install** button.
6. When the authentication dialog appears, enter your user password and click **Authenticate**.
7. Wait for the progress bar to finish installing. Once completed, click **Permissions** to configure if needed, or launch the app directly from Ubuntu Software or the Applications menu.

---

### Method 3: Install via Official Spotify APT Repository

1. Open the Terminal by pressing **Ctrl + Alt + T**.
2. Ensure `curl` is installed:
   ```bash
   sudo apt update && sudo apt install -y curl
   ```
3. Add the Spotify repository GPG signing key:
   ```bash
   curl -sS https://download.spotify.com/debian/pubkey_5384CE82BA52C83A.asc | sudo gpg --dearmor --yes -o /etc/apt/trusted.gpg.d/spotify.gpg
   ```
4. Add the official Spotify repository to your package sources:
   ```bash
   echo "deb http://repository.spotify.com stable non-free" | sudo tee /etc/apt/sources.list.d/spotify.list
   ```
5. Update your system package index and install Spotify:
   ```bash
   sudo apt update
   sudo apt install -y spotify-client
   ```
6. Launch Spotify from the Terminal by running `spotify` or finding it in the Application menu.
