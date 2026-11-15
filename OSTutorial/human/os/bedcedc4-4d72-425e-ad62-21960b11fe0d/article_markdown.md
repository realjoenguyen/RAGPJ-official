To turn off "Dim screen when inactive" in Ubuntu, open Settings, select the Power panel, and toggle off the Dim Screen option under the "Power Saving" section. You may also want to set Screen Blank to "Never" to prevent the screen from turning off completely. [1, 2, 3]  
Steps to Disable Dimming in Ubuntu: 
1. Open your Activities overview and search for Settings. 
2. Click on the Power tab in the left sidebar. 
3. Under the Power Saving section, toggle Dim Screen to OFF. 
4. Optional: Change the Screen Blank time to Never to stop the screen from sleeping. [2, 3, 4, 5]  
Alternative Command Line Method:You can also run this command in your terminal to disable it: [6]  
gsettings set org.gnome.settings-daemon.plugins.power idle-dim false
If you are using a lower-power mode (Power Saver), the screen might still dim on some versions. [7]  
AI can make mistakes, so double-check responses
[1] https://www.youtube.com/watch?v=kCuMGjw-SsI
[2] https://www.youtube.com/watch?v=kkgCCKE0xdQ
[3] https://help.ubuntu.com/stable/ubuntu-help/power-whydim.html.en
[4] https://help.ubuntu.com/stable/ubuntu-help/display-blank.html.en
[5] https://www.mobigyaan.com/enable-disable-dim-screen-ubuntu
[6] https://askubuntu.com/questions/565834/terminal-command-for-checking-unchecking-dim-screen-to-save-power
[7] https://www.reddit.com/r/linuxquestions/comments/utle2w/ubuntu_2204_is_there_a_way_to_disable_screen/