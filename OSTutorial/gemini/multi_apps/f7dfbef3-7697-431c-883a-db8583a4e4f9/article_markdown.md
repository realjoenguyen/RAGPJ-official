### Method 1: Using LibreOffice CLI (`libreoffice` / `soffice`)

1. In the open terminal window (which is currently in the target directory `~/Desktop`), type the following command:
   ```bash
   libreoffice --headless --convert-to pdf *.doc
   ```
   *(Alternatively, you can use `soffice --headless --convert-to pdf *.doc` or specify the output directory explicitly with `--outdir .`)*
2. Press **Enter** to execute.
3. Wait for LibreOffice to process all the files. Each converted `.pdf` file will be generated in the current directory matching the base name of each corresponding `.doc` file.

---

### Method 2: Using `lowriter` CLI

1. In the open terminal window, execute:
   ```bash
   lowriter --headless --convert-to pdf *.doc
   ```
2. Press **Enter**.
3. The command will invoke the LibreOffice Writer module in headless mode and convert all `.doc` files in the current folder to PDF format.

---

### Method 3: Using a Bash `for` Loop with LibreOffice

If you need to monitor conversion progress per individual file or handle files sequentially:

1. In the open terminal window, run:
   ```bash
   for f in *.doc; do libreoffice --headless --convert-to pdf "$f"; done
   ```
2. Press **Enter**.
