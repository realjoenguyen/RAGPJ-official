<Troubleshoot>
  <TroubleshootTitle>
    ### command not found: conda
  </TroubleshootTitle>
  <TroubleshootCause>
    The `command not found: conda` error occurs when your command line interface (CLI) can't find the conda command in order to use it. This might be because:
    * You don't have conda properly initialized.
    * You have set `auto_activate_base` to `false`.
    * You're using a shell that conda doesn't support.
    * Conda is not installed or the install was incomplete or corrupted.
    <Note>
      These issues primarily occur on macOS/Linux computers. Anaconda Distribution and Miniconda installations on Windows include [Anaconda Prompt](/reference/glossary#anaconda-prompt), which opens with conda initialized by default.
    </Note>
  </TroubleshootCause>
  <TroubleshootSolution>
    <AccordionGroup>
      <Accordion title="Initialize conda in your shell">
        If you recently installed Anaconda Distribution or Miniconda, make sure you closed and reopened your CLI to make conda's initialization take effect.
        <Tip>
          If you don't want to close your CLI, you can also use one of the following `source` commands to refresh your shell:
          <CodeGroup>
            ```sh bash theme={null}
            source ~/.bashrc
            ```
            ```sh zsh theme={null}
            source ~/.zshrc
            ```
            ```sh fish theme={null}
            source ~/.config/fish/config.fish
            ```
            ```sh cshrc theme={null}
            source ~/.cshrc
            ```
            ```sh xonshrc theme={null}
            source ~/.xonshrc
            ```
          </CodeGroup>
          <Comments>
            Use the command that matches your shell.
          </Comments>
        </Tip>
        You can also initialize conda directly from its `bin` directory:
        <CodeGroup>
          ```sh Initialization command theme={null}
          <PATH_TO_CONDA>/bin/conda init
          ```
          ```sh Examples theme={null}
          miniconda3/bin/conda init
          /opt/miniconda3/bin/conda init
          anaconda3/bin/conda init
          /opt/anaconda3/bin/conda init
          ```
        </CodeGroup>
        <Comments>
          Replace \<PATH\_TO\_CONDA> with a path to your conda installation.
        </Comments>
      </Accordion>
      <Accordion title="Set auto_activate_base to true">
        To see the value for `auto_activate_base`, run the following command:
        ```sh  theme={null}
        conda config --describe auto_activate_base
        ```
        If your terminal returns `false`, this means that conda is not automatically activating your base environment when you start a new shell. This behavior emulates your system Python, and some users prefer to have their conda environment be inactive until they need it. However, this is not conda's default behavior after installation.
        To change the value of `auto_activate_base` to `true`, run the following command:
        ```sh  theme={null}
        conda config --set auto_activate_base true
        ```
        If you have `auto_activate_base` set as `false`, the conda command will still be available as a shell function, but your base environment will not be active when a new shell is started. To activate your base environment, run `conda activate`.
      </Accordion>
      <Accordion title="Use a shell that conda supports">
        For information on which shells conda supports, see [Conda activate](https://docs.conda.io/projects/conda/en/stable/dev-guide/deep-dives/activation.html#conda-activate) in the official conda documentation.
      </Accordion>
      <Accordion title="Verify your installation of conda">
        If you have tried to initialize conda in your shell but it didn't work, try uninstalling and reinstalling [Anaconda Distribution](/getting-started/anaconda/main) or [Miniconda](/getting-started/miniconda/main).
        <Tip>
          Make sure that you say yes to the initialization option, and, if installing from the CLI, reinitialize your shell by restarting it or using its `source` command. For more information, see [Initialize conda in your shell](#initialize-conda-in-your-shell).
        </Tip>
      </Accordion>
    </AccordionGroup>
  </TroubleshootSolution>
</Troubleshoot>
## Quickstart install instructions
These command line instructions will get you set up quickly with the latest Miniconda installer. Follow the steps for your system to download and install Miniconda, then follow the steps in **Verify your install** above to verify your Miniconda installation.
<Warning>
  These quick install commands run a silent install. If you run a silent install, you are accepting Anaconda's Terms of Service (TOS) by default. Please make sure to review Anaconda's full TOS [here](https://anaconda.com/legal) before proceeding with silent installations.
</Warning>
<Tabs>
  <Tab title="Linux">
    1. Run the following four commands to download and install the latest Linux installer for your chosen chip architecture. Line by line, these commands:
       * create a new directory named "miniconda3" in your home directory.
       * download the Linux Miniconda installation script for your chosen chip architecture and save the script as `miniconda.sh` in the miniconda3 directory.
       * run the `miniconda.sh` installation script in silent mode using bash.
       * remove the `miniconda.sh` installation script file after installation is complete.
       <CodeGroup>
         ```sh 64-bit theme={null}
         mkdir -p ~/miniconda3
         wget https://repo.anaconda.com/miniconda/Miniconda3-latest-Linux-x86_64.sh -O ~/miniconda3/miniconda.sh
         bash ~/miniconda3/miniconda.sh -b -u -p ~/miniconda3
         rm ~/miniconda3/miniconda.sh
         ```
         ```sh AWS Graviton 2/ARM 64 theme={null}
         mkdir -p ~/miniconda3
         wget https://repo.anaconda.com/miniconda/Miniconda3-latest-Linux-aarch64.sh -O ~/miniconda3/miniconda.sh
         bash ~/miniconda3/miniconda.sh -b -u -p ~/miniconda3
         rm ~/miniconda3/miniconda.sh
         ```
         ```sh IBM Z theme={null}
         mkdir -p ~/miniconda3
         wget https://repo.anaconda.com/miniconda/Miniconda3-latest-Linux-s390x.sh -O ~/miniconda3/miniconda.sh
         bash ~/miniconda3/miniconda.sh -b -u -p ~/miniconda3
         rm ~/miniconda3/miniconda.sh
         ```
       </CodeGroup>
       <Accordion title="To download an older version">
         You can find different versions of the Linux installer at `<https://repo.anaconda.com/miniconda>`.
         For example, to download an older version of Miniconda for Python 3.12 for an 64-bit version of Linux, replace the `wget` command for the latest installer with the following `wget` command instead:
         ```sh  theme={null}
         wget https://repo.anaconda.com/miniconda/Miniconda3-py312_24.5.0-0-Linux-x86_64.sh -O ~/miniconda3/miniconda.sh
         ```
       </Accordion>
    2. After installing, close and reopen your terminal application or refresh it by running the following command:
       ```sh  theme={null}
       source ~/miniconda3/bin/activate
       ```
    3. Then, initialize conda on all available shells by running the following command:
       ```sh  theme={null}
       conda init --all
       ```
       <Note>
         Using `conda init` modifies some of your shell configuration files, such as `.bash_profile` or `.zshrc`. To test which files `conda init` is going to modify on your system, run the command with the `--dry-run` flag.
         ```sh  theme={null}
         conda init --all --dry-run
         ```
         Including `--dry-run` prevents conda from making any actual file updates.
       </Note>
    If you don't initialize conda after installation, you might see a "conda not found" error, even though conda is installed. See the [Conda: command not found](/reference/troubleshooting#command-not-found%3A-conda) troubleshooting topic for possible solutions.
  </Tab>
</Tabs>