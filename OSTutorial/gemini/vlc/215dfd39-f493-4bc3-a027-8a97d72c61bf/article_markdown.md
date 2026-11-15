### Method 1: Via VLC Preferences (GUI)

1. In the running VLC media player window, click **Tools** on the top menu bar and select **Preferences** (or press **Ctrl + P**).
2. At the bottom-left corner of the **Simple Preferences** window, locate the **Show settings** section and select the **All** radio button.
3. In the left sidebar of the **Advanced Preferences** window, expand **Interface** by clicking the arrow next to it, then expand **Main interfaces**.
4. Click on **Qt** under **Main interfaces**.
5. In the right-hand panel, find the option labeled **Display background cone or art**.
6. Uncheck the checkbox next to **Display background cone or art**.
7. Click the **Save** button in the bottom-right corner of the dialog.

---

### Method 2: Via VLC Configuration File (Terminal)

1. Open the **Terminal** application (press **Ctrl + Alt + T**).
2. Run the following command to disable the background cone directly in the VLC configuration file:
   ```bash
   sed -i 's/^#\?qt-bgcone=.*/qt-bgcone=0/' ~/.config/vlc/vlcrc
   ```
   *(If the key does not exist yet, append it by running: `grep -q '^qt-bgcone=' ~/.config/vlc/vlcrc || echo 'qt-bgcone=0' >> ~/.config/vlc/vlcrc`)*
