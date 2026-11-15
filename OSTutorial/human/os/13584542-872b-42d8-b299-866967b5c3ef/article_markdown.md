1. Open your terminal.
2. Run the following command to retrieve your default terminal profile ID and store it in a temporary variable:
   ```bash
   PROFILE=$(gsettings get org.gnome.Terminal.ProfilesList default | tr -d \')
   ```
3. Run this command to enable the custom default size setting for your profile:
   ```bash
   gsettings set org.gnome.Terminal.Legacy.Profile:/org/gnome/terminal/legacy/profiles:/:$PROFILE/ use-custom-default-size true
   ```
4. Run this command to permanently set the default width (columns) to 132:
   ```bash
   gsettings set org.gnome.Terminal.Legacy.Profile:/org/gnome/terminal/legacy/profiles:/:$PROFILE/ default-size-columns 132
   ```
5. Run this command to permanently set the default height (rows) to 43:
   ```bash
   gsettings set org.gnome.Terminal.Legacy.Profile:/org/gnome/terminal/legacy/profiles:/:$PROFILE/ default-size-rows 43
   ```
6. Close all terminal windows and open a new one to apply the permanent size change.