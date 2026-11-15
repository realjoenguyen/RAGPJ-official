### Method 1: Initialize Existing Conda Installation (If Already Installed)

If Miniconda or Anaconda is already installed on your system (e.g., in your home directory or `/opt`), the error occurs because the executable is not in your current shell's `PATH`.

1. Click inside the open **Terminal** window to ensure it is focused.
2. Check for standard installation paths by running:
   ```bash
   find ~ /opt -maxdepth 3 -name conda -type f 2>/dev/null
   ```
3. Depending on where Conda is located:
   - **If located at `~/miniconda3`:**
     ```bash
     eval "$($HOME/miniconda3/bin/conda shell.bash hook)"
     ~/miniconda3/bin/conda init bash
     source ~/.bashrc
     ```
   - **If located at `~/anaconda3`:**
     ```bash
     eval "$($HOME/anaconda3/bin/conda shell.bash hook)"
     ~/anaconda3/bin/conda init bash
     source ~/.bashrc
     ```
   - **If located at `/opt/conda` or `/opt/miniconda3`:**
     ```bash
     eval "$(/opt/conda/bin/conda shell.bash hook 2>/dev/null || /opt/miniconda3/bin/conda shell.bash hook)"
     conda init bash
     source ~/.bashrc
     ```
4. Verify that `conda` works right away:
   ```bash
   conda --version
   ```
5. Proceed with your package installation:
   ```bash
   conda install datasets
   ```

---

### Method 2: Fresh Install of Miniconda via Terminal

If Conda is not installed on the virtual machine, install Miniconda to enable `conda` commands immediately.

1. In the open **Terminal** window, download the latest Miniconda installer for Linux 64-bit:
   ```bash
   wget https://repo.anaconda.com/miniconda/Miniconda3-latest-Linux-x86_64.sh -O miniconda.sh
   ```
2. Run the installer in batch (silent) mode to install Miniconda into `~/miniconda3`:
   ```bash
   bash miniconda.sh -b -p $HOME/miniconda3
   ```
3. Remove the installer file:
   ```bash
   rm miniconda.sh
   ```
4. Initialize Conda for your Bash shell:
   ```bash
   ~/miniconda3/bin/conda init bash
   ```
5. Reload your shell configuration to make `conda` available in the current session without reopening the terminal:
   ```bash
   source ~/.bashrc
   ```
6. Verify the installation:
   ```bash
   conda --version
   ```
7. Run your desired command:
   ```bash
   conda install datasets
   ```
